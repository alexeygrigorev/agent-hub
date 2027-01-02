import {validNativeAbsenceEvidence} from './machine-native-inventory';
import {terminalReceipt} from './terminal-receipts';
import { SessionIntakeLink } from './session-intake-link';
import { IntakeRelations } from './intake-relations';
import {listProjectIntakes} from './intake-list';
import {buildIntakeStats} from './intake-stats';
import {buildProjectFunnel, FUNNEL_WINDOWS, startToMergeSamples, type FunnelWindow} from './outcome-funnel';
import {boundWorkspace,checkoutWorkspace,mergeWorkspaceBinding,unwrapHubWorktreePath,type WorkspaceBinding} from './workspace-binding';
import { MeteredDb, initializeSchema, schemaMigrationCeiling } from './db';
import { hostSupportsEngineMode, DESKTOP_BROWSER_CAPABILITIES, isDesktopBrowserIntake } from './routing-pool';
import { continuationRouteEnabled } from './continuation-policy';
import { SqlReceiptMeter, SQL_PROBE_HEADER, wrapSqlNamespaces } from './sql-receipt';
import { sha256Hex } from './crypto';
import { operatorPhase, operatorStepOf, validateOperatorStepInput, type OperatorStep } from './operator-step';
import { QUALIFIED_REPOSITORY_WORKSPACE, qualifiedRepositoryWorkspace, repositoryCloneUrl } from './repository-identity';
import { actorFrom, bodyObject, boundedString, error, forbiddenScope, hasScope, HttpError, json } from './http';
import { advanceDispatch } from './dispatch';
import { pickCommittedModelRoute, quotaExhaustedRefusal, type PickedRoute, type PickDiagnostics, type PickInput } from './model-picker';
const START_REASON_REFUSAL='Deep tier and high or max effort need a reason. The default is to fix the cause, not to restart on a heavier route. Repeat with --reason "<why>"; the reason is stored on the session and shown in hub sessions show.';
const WORKSPACE_PREFLIGHT_REASONS = new Set(['workspace_unavailable', 'workspace_outside_allowlist', 'invalid_workspace']);
const START_FAILURE_FALLBACK_CAUSE: Readonly<Record<string, string>> = {
  workspace_unavailable: 'workspace preflight refused: path does not exist; Hub will not create it',
  workspace_outside_allowlist: 'workspace preflight refused: workspace is outside enrolled roots',
  invalid_workspace: 'workspace preflight refused: invalid workspace path',
  repository_workspace_unavailable: 'no connected host has an enrolled checkout for this repository',
  disk_floor_exceeded: 'host disk free space is below the configured floor',
  host_disk_low: 'host disk free space is below the configured floor',
  insufficient_disk: 'host disk free space is below the configured floor',
};
function startFailureCause(reason: string | undefined, detail: string | undefined): string | undefined {
  const cleanDetail = typeof detail === 'string' && detail.trim() ? detail.trim() : undefined;
  if (cleanDetail) {
    if (reason && WORKSPACE_PREFLIGHT_REASONS.has(reason) && !cleanDetail.toLowerCase().includes('preflight')) {
      return `workspace preflight refused: ${cleanDetail}`;
    }
    return cleanDetail;
  }
  return reason ? START_FAILURE_FALLBACK_CAUSE[reason] : undefined;
}
import {buildStartPickerEvidence, normalizeStartPickerEvidence} from './start-picker-evidence';
import { isOrchestratorLaunch, sessionPurpose, defaultTimeoutSeconds } from './session-purpose';
import { defaultSessionMemoryMb, SESSION_MEMORY_CAPABILITY, validSessionMemoryMb } from './session-memory';
import {inheritedModelConstraints,normalizeModelConstraint,remoteAncestors,type InheritedModelConstraint,type Parent as ConstraintAncestor} from './intake-model-constraints';
import { codeTask, commitCitesIntake, directMainAllowed, isDirectMain, isNoBranchRepo, mergeEvidenceShapeError, mergeGateAll, mergeGaps, prOnlyOrdered, readOnlyBrief } from './merge-gate';
import { githubClient, hubGitHubToken, observeLandedCommit, readSweepMarker, sweepDue, tallyChecks,
  LANDED_SWEEP_MAX_INTAKES_PER_ALARM, LANDED_SWEEP_MIN_INTERVAL_MS, type FetchImpl, type GitHubClient, type LandedSweepMarker } from './landed-close';
import { completionGitReference, exitGitStateShapeError, prResolutionShapeError, readUnmergedSweepMarker,
  unmergedProblems, unmergedSweepDue, UNMERGED_SWEEP_INTERVAL_MS, UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE,
  STALE_PR_AGE_MS, type ExitGitState, type UnmergedSweepMarker } from './unmerged-sweep';
import { designReviewEvidenceShapeError, detectUiTask, ensureDesignAc, evaluateDesignGate, extractChangedFilesFromEvents, normalizePathList, type DesignGateEvent } from './design-gate';
import {
  PR_FIX_STARTED_KIND, PR_OPENED_KIND, PR_STEWARD_MARK_INTERVAL_MS, PR_STEWARD_MAX_PRS_PER_ALARM,
  livePrStewardGitHub, prClaimRefusal, prFixPrompt, prFixStarted, prOpenedShapeError, recordedPrListText, recordedPrs,
  stewardPass, unmergedPrs,
  type FixStart, type PrHeadState, type PrStewardGitHub, type RecordedPr, type StewardOutcome,
} from './pr-steward';
import { nativeOom, nativeReturncode } from './native-exit';
import { HOST_INVENTORY_LOST_MS } from './session-liveness';
import { PROJECT_WORK_SCHEMA, ProjectWork, type ProjectWorkHooks } from './project-work';
import {
  BLOCKED_WAIT_MS, COMPLETION_ACTOR, ENGINE_PREFLIGHT_FAILURES, ENGINE_AUTH_REJECTED_REASON, MAX_CREDENTIAL_RELAUNCHES, CREDENTIAL_RELAUNCH_OVERRIDE, credentialRelaunchDelay, engineAuthRejected, isFastStartRefusal, RETRY_ACTOR, VERIFICATION_ACTOR, DEVELOPER_ALERT_RECIPIENT, HARD_BLOCKERS, DEADLINE_REASON, OOM_REASON, MAX_START_TIMEOUT_SECONDS, MAX_DEADLINE_CONTINUATIONS, STANDING_ROLE_GRACE_MS, isStandingRoleLaunch, continuationLimit, urgentContinuationLimit, isUrgentPriority, parseIntakePriority, DEFAULT_INTAKE_PRIORITY, shouldSwitchRoute, shouldEarlyRecover, SILENT_NO_PROGRESS_MS, NO_PROGRESS_REASON, WATCHDOG_RECHECK_MS, LAUNCH_EXPIRED_UNCONFIRMED_REASON, NATIVE_EXIT_124_REASON, MAX_AUTO_RETRIES, MAX_CONTINUATION_TRIES, MAX_DELIVERY_TRIES, MAX_RETRY_START_TRIES, MAX_VERIFICATION_ATTEMPTS, MAX_VERIFICATION_START_TRIES,
  LAUNCH_SPEC_LIMIT, basePrompt, completionClaim, continuationBudget, continuationPrompt, deliveryBody, exitCause, fitPromptToLaunchBudget, promptWithContract, retryDelay, retryPrompt, stripCompletion, taskBlocker, unwrapEvidence, verificationPrompt, verificationVerdict, verdictProblem, verifierNoVerdictCause, verifierWaitsOnQuota,
  type CompletionClaim, type CompletionRecord, type ContinuationSnapshot, type TaskBlocker, type VerificationAction, type VerificationVerdict,
} from './task-completion';
import type { Actor, Hub2Env, JsonRecord } from './types';

// Use exactly the same pending/current-attempt predicate for the bounded
// drain and its alarm. Terminal actions never expire with intake age.
const COMPLETION_DUE = `CASE
  WHEN json_extract(i.final_evidence_json,'$.completion.verification.state')='pending'
    THEN json_extract(i.final_evidence_json,'$.completion.verification.next_action_at')
  WHEN json_extract(i.final_evidence_json,'$.completion.continuation.state')='pending'
    THEN json_extract(i.final_evidence_json,'$.completion.continuation.next_action_at')
  WHEN json_extract(i.final_evidence_json,'$.completion.delivery.state')='pending'
    THEN json_extract(i.final_evidence_json,'$.completion.delivery.next_action_at') END`;
// Accepted is terminal and grows forever; only its pending delivery needs the
// completion loop, and delivery retries (<=30 min apart) refresh updated_at, so
// accepted rows are scanned only inside a bounded recent window (indexed by
// intakes_status_updated). The window start is the one bound parameter.
export const ACCEPTED_COMPLETION_WINDOW_MS = 7 * 24 * 60 * 60_000;
const COMPLETION_ELIGIBLE = `(i.status IN ('open','failed','completed-awaiting-review')
    OR (i.status='accepted' AND i.updated_at>=?))
  AND json_extract(i.final_evidence_json,'$.completion.controlled')=1
  AND json_extract(i.final_evidence_json,'$.completion.session_id')=i.session_id
  AND EXISTS(SELECT 1 FROM dispatch_sagas s WHERE s.session_id=i.session_id AND s.intake_id=i.id
    AND json_extract(s.routing_json,'$.completion_contract')=1)`;

// Failed attempts whose saga carries no completion contract (operator shells,
// scheduled runs, legacy starts) have no completion loop: Hub retries them
// itself. The scan joins the completed saga of the current attempt, skips
// operator stops and completion-owned records, and derives the due time from
// the durable retry marker, else one first backoff step after the saga
// completed (which also adopts intakes that failed before this loop existed).
const FIRST_RETRY_DELAY_MS = 60_000;
const FAILED_RETRY_CANDIDATES = `SELECT i.id, i.project, i.status, i.session_id, i.final_evidence_json, i.updated_at,
    s.updated_at AS saga_updated_at, s.created_at AS saga_created_at, s.launch_spec_json, s.routing_json, s.operation_id AS saga_operation_id, s.machine_id AS saga_machine_id,
    COALESCE(json_extract(i.final_evidence_json,'$.auto_retry.next_action_at'), s.updated_at + ${FIRST_RETRY_DELAY_MS}) AS retry_due
  FROM intakes i JOIN dispatch_sagas s ON s.session_id=i.session_id AND s.intake_id=i.id AND s.state='complete'
  WHERE i.status='failed' AND i.schedule_id IS NULL AND i.route_registered=1
    AND json_extract(s.launch_spec_json,'$.start_canary') IS NOT 1
    AND json_extract(i.final_evidence_json,'$.completion.controlled') IS NOT 1
    AND json_extract(i.final_evidence_json,'$.stop_requested') IS NOT 1
    AND COALESCE(json_extract(i.final_evidence_json,'$.reason'),'')<>'stop_confirmed'
    AND json_type(i.final_evidence_json,'$.standing_role_down') IS NULL
    AND json_extract(i.final_evidence_json,'$.auto_retry.state') IS NULL`;
// The scan keeps the earliest-due candidates; the pass writes terminal
// markers (bound spent, hard blocker) as soon as a row is scanned, so the
// due filter only gates starting a new session.
const FAILED_RETRY_DUE = `SELECT * FROM (${FAILED_RETRY_CANDIDATES}) ORDER BY retry_due, updated_at, id LIMIT 8`;
type FailedRetryRow = {
  id: string; project: string; status: string; session_id: string; final_evidence_json: string | null; updated_at: number;
  saga_updated_at: number; saga_created_at: number; launch_spec_json: string; routing_json: string | null; saga_operation_id: string; saga_machine_id: string; retry_due: number;
};

const SCHEMA = [
  `CREATE TABLE intakes (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL,
    text TEXT NOT NULL, acceptance_criteria_json TEXT NOT NULL,
    status TEXT NOT NULL, assigned_machine_id TEXT, assigned_actor_id TEXT, session_id TEXT,
    final_evidence_json TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    original_title TEXT,original_text TEXT,source_json TEXT NOT NULL DEFAULT '{"type":"user"}',priority INTEGER NOT NULL DEFAULT 2,owner_actor_id TEXT,route_registered INTEGER NOT NULL DEFAULT 0,route_next_action_at INTEGER NOT NULL DEFAULT 0,parent_intake_id TEXT,schedule_id TEXT,occurrence_id TEXT
  )`,
  'CREATE INDEX intake_route_pending ON intakes(route_registered,route_next_action_at,id) WHERE route_registered=0',
  'CREATE UNIQUE INDEX intakes_occurrence ON intakes(occurrence_id) WHERE occurrence_id IS NOT NULL',
  'CREATE INDEX intakes_schedule ON intakes(schedule_id,status,id) WHERE schedule_id IS NOT NULL',
  'CREATE INDEX intakes_status_updated ON intakes(status, updated_at, id)',
  'CREATE INDEX intakes_updated ON intakes(updated_at, id)',
  `CREATE TABLE intake_events (
    task_id TEXT NOT NULL, seq INTEGER NOT NULL, event_key TEXT NOT NULL UNIQUE,
    actor_id TEXT NOT NULL, kind TEXT NOT NULL, body_json TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY(task_id, seq)
  ) WITHOUT ROWID`,
  `CREATE TABLE idempotency (
    scope TEXT NOT NULL, request_key TEXT NOT NULL, request_digest TEXT NOT NULL,
    response_json TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    PRIMARY KEY(scope, request_key)
  )`,
  'CREATE INDEX idempotency_expiry ON idempotency(expires_at, scope, request_key)',
  `CREATE TABLE dispatch_sagas (
    operation_id TEXT PRIMARY KEY, request_digest TEXT NOT NULL, request_key TEXT NOT NULL,
    intake_id TEXT NOT NULL, session_id TEXT NOT NULL UNIQUE, machine_id TEXT NOT NULL, account_id TEXT,
    attempt_operation_id TEXT NOT NULL,
    launch_spec_json TEXT NOT NULL,routing_json TEXT,retry_count INTEGER NOT NULL DEFAULT 0,native_id TEXT,route_registered INTEGER NOT NULL DEFAULT 0,
    epoch INTEGER, state TEXT NOT NULL, attempt INTEGER NOT NULL, next_action_at INTEGER,due INTEGER GENERATED ALWAYS AS(next_action_at IS NOT NULL) VIRTUAL,
    last_reason TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
  )`,
  'CREATE INDEX dispatch_saga_deadline ON dispatch_sagas(due,next_action_at, operation_id) WHERE due=1',
  ...PROJECT_WORK_SCHEMA,
];


type IntakeRow = {
  id: string; project: string; title: string; text: string; acceptance_criteria_json: string;
  status: string; assigned_machine_id: string | null; assigned_actor_id: string | null; session_id: string | null;
  final_evidence_json: string | null; created_at: number; updated_at: number;
  original_title?:string|null;original_text?:string|null;source_json?:string;priority?:number;owner_actor_id?: string | null; route_registered?: number; route_next_action_at?: number;
  parent_intake_id?: string | null; schedule_id?: string | null; occurrence_id?: string | null;
};
type SagaRow = {
  operation_id: string; request_digest: string; request_key: string; intake_id: string;
  session_id: string; machine_id: string; account_id: string | null; attempt_operation_id: string;
  launch_spec_json: string; epoch: number | null; state: string;
  attempt: number; retry_count: number; next_action_at: number | null; last_reason: string | null; native_id: string | null;
  routing_json: string | null;route_registered:number;created_at:number;
};
const INTAKE_CONTEXT_FIELDS = ['current_state', 'next_step', 'owner', 'uncertainty'] as const;
type IntakeAssignment = {
  expected_version: number;
  force: boolean;
  provenance?: JsonRecord;
  context?: JsonRecord;
  launch: JsonRecord;
};

type IntakeEventRow = { seq: number; actor_id: string; kind: string; body_json: string; at: number };

/** Per-project intake, queue, idempotency and launch-saga owner. */
export class ProjectDO {
  protected readonly db: MeteredDb;
  private readonly sqlReceipts: SqlReceiptMeter;
  private readonly env: Hub2Env;
  private readonly work: ProjectWork;
  private readonly sessionLinks: SessionIntakeLink;
  private readonly relations: IntakeRelations;
  private readonly ready: Promise<void>;
  private constructorMs = 0;
  private readonly eventSequences=new Map<string,number>();
  private pendingSequences:Map<string,number>|undefined;
  private routingQueue:Promise<void>=Promise.resolve();
  /** Progress watchdog: next check time per running attempt (in memory; after a
   * restart every running attempt is simply re-checked once). */
  private readonly watchdogNext=new Map<string,number>();

  constructor(private readonly ctx: DurableObjectState, env: Hub2Env) {
    const started = performance.now();
    this.db = new MeteredDb(ctx.storage.sql);
    this.sessionLinks = new SessionIntakeLink(this.db, callback => this.transaction(callback), (...args) => this.appendEvent(...args));
    this.relations = new IntakeRelations(this.db, {
      transaction: callback => this.transaction(callback),
      append: (...args) => this.appendEvent(...args),
      canRead: (actor, intake) => this.canReadIntake(actor, intake as IntakeRow),
      canWrite: (actor, intake) => this.canProject(actor, intake.project, 'intake:write'),
    });
    this.sqlReceipts = new SqlReceiptMeter(this.db);
    this.env = wrapSqlNamespaces(env, this.sqlReceipts) as Hub2Env;
    this.work = new ProjectWork(ctx, this.db, {
      authorize: (actor, intakeId) => this.workAuthorized(actor, intakeId),
      active: scheduleId => this.scheduleHasActiveSession(scheduleId),
      occurrence: record => this.scheduleOccurrence(record),
    });
    // v4 is the oldest supported snapshot. Some v4 projects already carry
    // this additive index from incident recovery.
    this.ready = initializeSchema(ctx, this.db, 5, SCHEMA, [[], [], [], [
      "CREATE INDEX IF NOT EXISTS dispatch_sagas_live_intake ON dispatch_sagas(intake_id) WHERE state<>'complete'",
    ]], async () => {
      this.reopenRetiredUnverifiedIntakes();
      await this.retryPendingIntakeRoutes();
      await this.scheduleNext();
      this.constructorMs = performance.now() - started;
    }, 4, schemaMigrationCeiling(env.HUB2_SCHEMA_MIGRATIONS, 4, 5));
  }

  async fetch(request: Request): Promise<Response> {
    return this.sqlReceipts.measure(() => this.handleFetch(request), request.headers.get(SQL_PROBE_HEADER));
  }

  private async handleFetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    try {
      await this.ready;
      if (['/_internal/finish-dead-letter','/_internal/stopped-finish'].includes(url.pathname) && request.method==='POST')
        return await terminalReceipt(request,this.db,fn=>this.transaction(fn),(...args)=>this.appendEvent(...args),id=>this.intakeContext(id));
      if(url.pathname==='/_internal/session-wake'&&request.method==='POST')return await this.sessionWakeInternal(request);
      if(url.pathname==='/_internal/evidence-read'&&request.method==='POST')return await this.evidenceRead(request);
      if (url.pathname === '/_internal/finish' && request.method === 'POST') return await this.finishInternal(request);
      if (url.pathname === '/_internal/started' && request.method === 'POST') return await this.startedInternal(request);
      if (url.pathname === '/_internal/register-session' && request.method === 'POST') return await this.registerSessionInternal(request);
      if ((url.pathname === '/_internal/stopped' || url.pathname === '/_internal/reaped') && request.method === 'POST') return await this.stoppedInternal(request);
      if (url.pathname === '/_internal/auth-fallback' && request.method === 'POST') return await this.authFallbackInternal(request);
      if (url.pathname === '/_internal/requeue' && request.method === 'POST') return await this.requeueInternal(request);
      if (url.pathname === '/_internal/claim' && request.method === 'POST') return await this.claimInternal(request);
      if (url.pathname === '/_internal/admission' && request.method === 'POST') return await this.admissionInternal(request);
      if (url.pathname === '/_metrics' && request.method === 'GET') return json({ counts: this.db.snapshot(), constructor_ms: this.constructorMs });
      if(url.pathname==='/api/schedules'&&request.method==='POST'){
        const actor=actorFrom(request),body=await bodyObject(request.clone(),32768);
        const parent=typeof body.intake_id==='string'?this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',body.intake_id):undefined;
        const payload=body.payload as JsonRecord|undefined,launch=payload?.start as JsonRecord|undefined||payload;
        if(launch?.engine==='shell'&&!hasScope(actor,'operator:admin'))return error('forbidden',403);
        if(parent&&(['root','writer'].includes(String(body.kind))?!this.canProject(actor,parent.project,'session:start'):!hasScope(actor,'operator:admin')&&!hasScope(actor,'message:send')))return error('schedule_effect_forbidden',403);
      }
      const workResponse = await this.work.fetch(request);
      if (workResponse) {
        if (!['GET', 'HEAD'].includes(request.method) && workResponse.status < 400) await this.scheduleNext();
        return workResponse;
      }
      if (url.pathname === '/_internal/session-link' && request.method === 'POST') return await this.sessionLinks.receive(request);
      if (url.pathname === '/api/intakes' && request.method === 'POST') return await this.createIntake(request);
      if (url.pathname === '/api/intakes' && request.method === 'GET') return this.listIntakes(request);
      const relation = url.pathname.match(/^\/api\/intakes\/([^/]+)\/(depend|links|artifacts)(?:\/([^/]+))?$/);
      if (relation) return await this.relations.fetch(request, decodeURIComponent(relation[1]), relation[2], relation[3] && decodeURIComponent(relation[3]))
        ?? error('method_not_allowed', 405, `${request.method} is not supported on /${relation[2]}`);
      const ancestor = url.pathname.match(/^\/_internal\/model-constraint-ancestor\/([^/]+)$/);
      if (ancestor && request.method === 'GET') {
        const row = this.db.one<ConstraintAncestor>('SELECT id,parent_intake_id,source_json FROM intakes WHERE id=?', decodeURIComponent(ancestor[1]));
        return row ? json(row) : error('intake_not_found', 404);
      }
      const prerequisites = url.pathname.match(/^\/_internal\/prerequisites\/([^/]+)$/);
      if (prerequisites && request.method === 'GET') return this.relations.internalPrerequisites(decodeURIComponent(prerequisites[1]));
if (url.pathname === '/api/intakes/funnel') {
        return request.method === 'GET' ? this.funnelIntake(request) : error('method_not_allowed', 405);
      }
      const match = url.pathname.match(/^\/api\/intakes\/([^/]+)(?:\/(start|assign|continue|history|append|amend|events|context|audit|discard|finished|merge-evidence|merge-state|reevaluate|rearm|stats|promote|operator-step))?$/);
      if (!match) return error('not_found', 404);
      const intakeId = this.resolveIntakeRef(actorFrom(request), decodeURIComponent(match[1]));
      if (match[2] === 'start' && request.method === 'POST') return await this.startIntake(request, intakeId);
      if (match[2] === 'assign' || match[2] === 'continue') {
        if (request.method !== 'POST') return error('method_not_allowed', 405);
        return match[2] === 'assign' ? await this.assignCompat(request, intakeId) : await this.continueCompat(request, intakeId);
      }
      if (match[2] === 'discard' && request.method === 'POST') return await this.discardUnused(request, intakeId);
      if (match[2] === 'history' && request.method === 'GET') return this.history(request, intakeId);
      if(match[2]==='append'&&request.method==='POST')return await this.appendIntake(request,intakeId);
      if(match[2]==='amend'&&request.method==='POST')return await this.amendIntake(request,intakeId);
      if(match[2]==='finished'&&request.method==='POST')return await this.sessionFinished(request,intakeId);
      if(match[2]==='merge-evidence'&&request.method==='POST')return await this.mergeEvidence(request,intakeId);
      if(match[2]==='merge-state'&&request.method==='GET')return this.mergeState(request,intakeId);
      if(match[2]==='reevaluate'&&request.method==='POST')return await this.reevaluate(request,intakeId);
      if(match[2]==='rearm')return request.method==='POST'?await this.rearmContinuation(request,intakeId):error('method_not_allowed',405);
      if(match[2]==='stats')return request.method==='GET'?this.statsIntake(request,intakeId):error('method_not_allowed',405);
      if(match[2]==='promote')return request.method==='POST'?await this.promoteIntake(request,intakeId):error('method_not_allowed',405);
      if(match[2]==='operator-step')return request.method==='POST'?await this.operatorStepUpdate(request,intakeId):error('method_not_allowed',405);
      if(match[2]==='events'&&request.method==='POST')return await this.eventsCompat(request,intakeId);
      if(match[2]==='context'&&request.method==='GET')return this.contextView(request,intakeId);
      if(match[2]==='audit'&&request.method==='GET')return this.history(request,intakeId);
      if(!match[2]&&request.method==='POST')return await this.updateCompat(request,intakeId);
      if (!match[2] && request.method === 'GET') return this.showIntake(request, intakeId);
      if(!match[2]&&request.method==='PATCH')return await this.editIntake(request,intakeId);
      return error('not_found', 404);
    } catch (caught) {
      if (caught instanceof HttpError) return error(caught.code, caught.status, caught.detail);
      return error('internal_error', 500);
    }
  }

  async alarm(): Promise<void> {
    await this.ready;
    const now = Date.now();
    try {
      await this.work.alarm(now);
      await this.retryPendingIntakeRoutes(now);
      const due = this.db.all<{ operation_id: string }>(
        `SELECT operation_id FROM dispatch_sagas WHERE due=1 AND state IN ('pending_machine','staged') AND next_action_at <= ? ORDER BY next_action_at, operation_id LIMIT 20`, now,
      );
      for (const row of due) {
        if (!await this.dispatchSaga(row.operation_id)) break;
      }
      await this.runCompletionActions(now);
      this.runStandingRoleGraceAlerts(now);
      this.runOperatorStepQueue(now);
      await this.autoArchiveCanaryStarts(now);
      await this.runFailedIntakeRetries(now);
      await this.runLandedCommitSweep(now);
      await this.runUnmergedWorkSweep(now);
      await this.runPrSteward(now);
      await this.runProgressWatchdog(now);
    } catch (caught) {
      console.error('[hub2] project alarm failed:', caught);
    } finally {
      await this.scheduleNext();
    }
  }

  private async createIntake(request: Request): Promise<Response> {
    const actor = actorFrom(request);
    const project = new URL(request.url).searchParams.get('project') || '';
    if (!project || project.length > 180) return error('forbidden', 403);
    if (!this.canCreateIntake(actor, project)) {
      return forbiddenScope('intake:write', `grant intake:write with project:${project} (or worker intake:create with worker_project:${project}) or operator:admin`);
    }
    const body = await bodyObject(request, 65_536);
    normalizeCriteria(body);
    if(body.model_constraints!==undefined){
      if(!hasScope(actor,'operator:admin'))return error('forbidden',403,'only an operator can set model constraints');
      body.model_constraints=normalizeModelConstraint(body.model_constraints);
    }
    if (body.code_task !== undefined && typeof body.code_task !== 'boolean') return error('invalid_code_task',400);
    if (body.ui !== undefined && typeof body.ui !== 'boolean') return error('invalid_ui_flag', 400);
    const operatorParsed = validateOperatorStepInput(body.operator_step);
    if (operatorParsed.error) return error('invalid_operator_step', 400, operatorParsed.error);
    const priority = body.priority === undefined ? DEFAULT_INTAKE_PRIORITY : parseIntakePriority(body.priority);
    if (priority === null) return error('invalid_priority', 400);
    // Urgency buys longer limits, extra continuations and route switching; a
    // worker that may only create intakes must not self-escalate (edit needs intake:write).
    if (priority !== DEFAULT_INTAKE_PRIORITY && !this.canProject(actor, project, 'intake:write'))
      return forbiddenScope('intake:write', `setting priority needs intake:write with project:${project} or operator:admin`);
    const pathsNorm = normalizePathList(body.paths, 'paths');
    if (pathsNorm.error) return error('invalid_paths', 400, pathsNorm.error);
    const changedNorm = normalizePathList(body.changed_files, 'changed_files');
    if (changedNorm.error) return error('invalid_changed_files', 400, changedNorm.error);
    if (body.parent_intake_id !== undefined && body.parent_intake_id !== null && (typeof body.parent_intake_id !== 'string' || !body.parent_intake_id.trim())) return error('invalid_parent_intake_id', 400);
    if (typeof body.parent_intake_id === 'string' && body.parent_intake_id.trim().length < 6) return error('prefix_too_short', 400, 'parent_intake_id prefix must be at least 6 characters');
    if (typeof body.title !== 'string' || body.title.trim().length < 1 || body.title.length > 240) return error('invalid_title', 400);
    if (typeof body.text !== 'string' || body.text.trim().length < 1 || new TextEncoder().encode(body.text).byteLength > 32_768) return error('invalid_text', 400);
    const criteriaProblem = criteriaError(body.acceptance_criteria);
    if (criteriaProblem) return criteriaProblem;
    const key = this.idempotencyKey(request, body);
    if (!key) return error('idempotency_key_required', 400);
    const rawCriteria = (body.acceptance_criteria as string[]).map(value => value.trim());
    const resolvedCodeTask = typeof body.code_task === 'boolean' ? body.code_task : !readOnlyBrief(body.title, body.text, rawCriteria);
    const uiCheck = detectUiTask({
      project, title: body.title.trim(), text: body.text, acceptance_criteria: rawCriteria,
      ui: typeof body.ui === 'boolean' ? body.ui : undefined, code_task: resolvedCodeTask,
      paths: pathsNorm.paths, changed_files: changedNorm.paths,
    });
    const ensuredDesign = ensureDesignAc(rawCriteria, uiCheck.ui, ACCEPTANCE_CRITERIA_MAX_COUNT);
    const normalized = {
      title: body.title.trim(), text: body.text, acceptance_criteria: ensuredDesign.criteria,
      code_task: resolvedCodeTask,
      ...(uiCheck.ui || body.ui !== undefined ? { ui_task: uiCheck.ui } : {}),
      ...(body.ui !== undefined ? { ui: body.ui } : {}),
      ...(pathsNorm.paths?.length ? { paths: pathsNorm.paths } : {}),
      ...(changedNorm.paths?.length ? { changed_files: changedNorm.paths } : {}),
      ...(body.parent_intake_id !== undefined ? { parent_intake_id: body.parent_intake_id } : {}),
      ...(body.model_constraints !== undefined ? { model_constraints: body.model_constraints } : {}),
      ...(operatorParsed.step ? { operator_step: { kind: operatorParsed.step.kind, command: operatorParsed.step.command, target: operatorParsed.step.target } } : {}),
      ...(priority !== DEFAULT_INTAKE_PRIORITY ? { priority } : {}),
    };
    const digest = await sha256Hex(JSON.stringify(normalized));
    const prior = this.idempotent('intake:create', key, digest);
    if (prior instanceof Response) return prior;
    if (prior) {
      const existing = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', prior.id as string);
      if (!existing) return error('intake_not_found', 404);
      const routeReady = existing.route_registered === 1 || await this.registerIntakeRoute(existing);
      await this.scheduleNext();
      return routeReady ? this.showIntake(request, existing.id, 200) : error('route_registration_pending', 503);
    }
    const now = Date.now();
    const id = crypto.randomUUID();
    let explicitParentId: string | null | undefined;
    if (body.parent_intake_id !== undefined) {
      if (!hasScope(actor, 'operator:admin')) return forbiddenScope('operator:admin', 'only an operator can set parent_intake_id');
      const resolved = this.resolveParentIntakeId(id, body.parent_intake_id as string | null);
      if (resolved instanceof Response) return resolved;
      explicitParentId = resolved;
    }
    const parentIntakeId = explicitParentId !== undefined
      ? explicitParentId
      : (actor?.kind === 'agent' && actor.id.startsWith('session:') && actor.resource_id
        && !this.canProject(actor, project, 'intake:write') ? actor.resource_id : null);
    this.transaction(() => {
      this.db.run(`INSERT INTO intakes(id, project, title, text, acceptance_criteria_json, status, assigned_machine_id, assigned_actor_id, session_id, final_evidence_json, created_at, updated_at, owner_actor_id, route_registered, route_next_action_at,original_title,original_text,source_json,priority,parent_intake_id)
        VALUES (?, ?, ?, ?, ?, 'open', NULL, ?, NULL, NULL, ?, ?, ?, 0, ?,?,?,?,?,?)`, id, project, normalized.title, normalized.text, JSON.stringify(normalized.acceptance_criteria), actor?.id || 'operator', now, now, actor?.id || 'operator', now,normalized.title,normalized.text,JSON.stringify({type:'user',code_task:normalized.code_task,...(uiCheck.ui||body.ui!==undefined?{ui_task:uiCheck.ui}:{}),...(body.ui!==undefined?{ui_explicit:body.ui}:{}),...(uiCheck.reasons.length?{ui_reasons:uiCheck.reasons}:{}),...(normalized.model_constraints?{model_constraints:normalized.model_constraints}:{}),...((normalized as Record<string,unknown>).operator_step?{operator_step:{...((normalized as Record<string,unknown>).operator_step as Record<string,unknown>),state:'queued',queued_at:now}}:{})}),priority,parentIntakeId);
      this.appendEvent(id, `intake:${id}:created`, actor?.id || 'operator', 'created', { title: normalized.title, acceptance_criteria: normalized.acceptance_criteria, ...(ensuredDesign.added ? { design_ac_added: true, ui_reasons: uiCheck.reasons } : {}), ...((normalized as Record<string,unknown>).operator_step ? { operator_step: (normalized as Record<string,unknown>).operator_step } : {}) }, now);
      this.db.run('INSERT INTO idempotency(scope, request_key, request_digest, response_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)',
        'intake:create', key, digest, JSON.stringify({ id }), now, now + 180 * 24 * 60 * 60_000);
    });
    const created = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', id);
    const routeReady = !!created && await this.registerIntakeRoute(created);
    await this.scheduleNext();
    return routeReady ? this.showIntake(request, id, 201) : error('route_registration_pending', 503);
  }

  private listIntakes(request: Request): Response {
    const actor = actorFrom(request), query = new URL(request.url).searchParams;
    const project = query.get('project') || '';
    if (!this.canProject(actor, project, 'intake:read'))
      return forbiddenScope('intake:read', `listing intakes of ${project || 'a project'} needs intake:read with project:${project || '<owner/name>'} or operator:admin; a worker session reads its own and parent intake by id`);
    return listProjectIntakes(this.db,query,project);
  }

  private showIntake(request: Request, intakeId: string, status = 200): Response {
    const actor = actorFrom(request);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!row) return error('intake_not_found', 404);
    if (!this.canReadIntake(actor, row) && !(this.isWorkerParent(actor, row) && hasScope(actor, 'intake:read'))) return this.intakeReadDenied(row);
    return json({ intake: { ...this.viewIntake(row), depends_on: this.relations.prerequisites(row.id), artifacts: this.relations.artifacts(row.id) },
      task: this.taskCompat(row) }, status);
  }

  /** Version handle for compare-and-set callers (CLI `intake close/update/promote`): the row's updated_at. */
  private taskCompat(row: IntakeRow): JsonRecord {
    return { id: row.id, updated_at: row.updated_at, promoted_at: this.promotedAt(row), ...this.intakeContext(row.id), control: { version: row.updated_at } };
  }

  private promotedAt(row: IntakeRow): number | null {
    const source = this.parse(row.source_json) as JsonRecord | null;
    return typeof source?.promoted_at === 'number' && Number.isSafeInteger(source.promoted_at) && source.promoted_at > 0 ? source.promoted_at : null;
  }

  /** `hub intake stats <id>`: read-only timing, attempts, engines/accounts and blockers for one intake. */
  private statsIntake(request: Request, intakeId: string): Response {
    const actor = actorFrom(request);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!row) return error('intake_not_found', 404);
    if (!this.canReadIntake(actor, row) && !(this.isWorkerParent(actor, row) && hasScope(actor, 'intake:read'))) return this.intakeReadDenied(row);
    const sagas = this.db.all<SagaRow & { updated_at: number }>(
      'SELECT operation_id, session_id, machine_id, account_id, launch_spec_json, routing_json, retry_count, native_id, state, attempt, last_reason, created_at, updated_at FROM dispatch_sagas WHERE intake_id = ? ORDER BY created_at ASC, operation_id ASC LIMIT 200',
      row.id,
    );
    const events = this.db.all<IntakeEventRow>(
      "SELECT seq, actor_id, kind, body_json, at FROM intake_events WHERE task_id = ? AND kind IN ('native_session_started','finish_evidence_received','session_stopped','session_reaped','session_lost','session_launch_failed','task_retry_started','task_continuation_started','worker_append','task_acceptance_verified','intake_updated') ORDER BY seq ASC LIMIT 500",
      row.id,
    );
    const dependencies = this.relations.prerequisites(row.id);
    return json({ stats: buildIntakeStats(row, sagas, events, dependencies.length, Date.now()) });
  }

  /** `hub stats`: one project's outcome funnel for a window. Counts only — no
   *  intake text, titles or ids — so any holder of `intake:read` (including a
   *  task-scoped worker) may read it. The control aggregate fans out here. */
  private funnelIntake(request: Request): Response {
    const actor = actorFrom(request);
    if (!actor) return error('unauthorized', 401);
    if (!hasScope(actor, 'intake:read') && !hasScope(actor, 'operator:admin')) {
      return forbiddenScope('intake:read', 'the outcome funnel needs intake:read or operator:admin (counts only, no intake text)');
    }
    const query = new URL(request.url).searchParams;
    const rawWindow = query.get('window') ?? '24h';
    if (!(Object.keys(FUNNEL_WINDOWS) as string[]).includes(rawWindow)) {
      return error('invalid_stats_window', 400, 'window must be 24h, 7d, 30d or all');
    }
    const window = rawWindow as FunnelWindow;
    const now = Date.now();
    const since = window === 'all' ? 0 : now - FUNNEL_WINDOWS[window];
    const sagas = this.db.all<{ intake_id: string; session_id: string; created_at: number }>(
      'SELECT intake_id, session_id, created_at FROM dispatch_sagas WHERE created_at >= ? AND created_at <= ?',
      since, now,
    );
    const completions = this.db.all<{ body_json: string; at: number }>(
      "SELECT body_json, at FROM intake_events WHERE kind IN ('task_completion_claimed','task_unfinished') AND at >= ? AND at <= ?",
      since, now,
    ).map(row => ({ reason: String((this.parse(row.body_json) as JsonRecord | null)?.reason ?? 'unknown'), at: row.at }));
    const recoveryExhausted = this.db.all<{ task_id: string; at: number }>(
      `SELECT task_id, at FROM intake_events WHERE kind = 'developer_alert_raised' AND at >= ? AND at <= ?
       AND json_extract(body_json, '$.kind') = 'recovery_exhausted'`,
      since, now,
    );
    const merges = this.db.all<{ task_id: string; at: number }>(
      `SELECT task_id, at FROM intake_events WHERE kind = 'worker_append' AND at >= ? AND at <= ?
       AND json_extract(body_json, '$.evidence.kind') = 'merge_gate'`,
      since, now,
    );
    const mergedIds = [...new Set(merges.map(row => row.task_id).filter(Boolean))];
    const starts = mergedIds.length
      ? this.db.all<{ task_id: string; at: number }>(
        `SELECT task_id, MIN(at) AS at FROM intake_events WHERE kind = 'native_session_started' AND at <= ?
         AND task_id IN (${mergedIds.map(() => '?').join(',')}) GROUP BY task_id`,
        now, ...mergedIds,
      )
      : [];
    const funnel = buildProjectFunnel({
      project: '', sagas, completions, recoveryExhausted, merges, starts, now,
    });
    return json({
      ...funnel,
      window,
      window_ms: window === 'all' ? null : FUNNEL_WINDOWS[window],
      since,
      as_of: now,
      start_to_merge_samples: startToMergeSamples(merges, starts, now),
      provenance: 'hub2_project_do_funnel',
    });
  }

  /** `hub intake promote <id>`: stamp promoted_at on a queueable intake with CAS and idempotency. */
  private async promoteIntake(request: Request, intakeId: string): Promise<Response> {
    const actor = actorFrom(request);
    const body = await bodyObject(request, 4096);
    const key = this.idempotencyKey(request, body);
    if (!key) return error('idempotency_key_required', 400);
    const allowed = ['key', 'expected_version', 'expected_updated_at'];
    if (Object.keys(body).some(field => !allowed.includes(field))) return error('unknown_intake_field', 400);
    const expected = body.expected_version !== undefined ? body.expected_version : body.expected_updated_at;
    if (body.expected_version !== undefined && body.expected_updated_at !== undefined && body.expected_version !== body.expected_updated_at) {
      return error('invalid_expected_version', 400);
    }
    if (expected !== undefined && (typeof expected !== 'number' || !Number.isSafeInteger(expected) || expected < 0)) {
      return error('invalid_expected_version', 400);
    }
    const digest = await sha256Hex(JSON.stringify(body));
    const scope = 'intake:promote:' + intakeId;
    const replay = this.idempotent(scope, key, digest);
    if (replay instanceof Response) return replay;
    return this.transaction(() => {
      const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
      if (!row) return error('intake_not_found', 404);
      if (!this.canProject(actor, row.project, 'intake:write')) {
        return forbiddenScope('intake:write', `promoting intake ${row.id} needs intake:write with project:${row.project} or operator:admin`);
      }
      if (replay) return json({ intake: this.viewIntake(row), task: this.taskCompat(row), duplicate: true });
      if (expected !== undefined && expected !== row.updated_at) return error('version_conflict', 409);
      if (!['open', 'failed', 'needs_attention'].includes(row.status)) {
        return error(
          'intake_not_promotable',
          409,
          `intake ${row.id} has status ${row.status} and cannot be promoted; reopen with \`hub intake update ${row.id} --status open\` and start with \`hub sessions start --intake-task-id ${row.id}\``,
        );
      }
      const at = Math.max(Date.now(), row.updated_at + 1);
      const source = { ...((this.parse(row.source_json) as JsonRecord | null) ?? {}), promoted_at: at };
      const sourceJson = JSON.stringify(source);
      this.db.run('UPDATE intakes SET source_json = ?, updated_at = ? WHERE id = ?', sourceJson, at, row.id);
      this.appendEvent(row.id, 'promote:' + row.id + ':' + key, actor!.id, 'intake_promoted', { promoted_at: at }, at);
      this.db.run(
        'INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',
        scope, key, digest, JSON.stringify({ id: row.id, promoted_at: at }), at, at + 180 * 86400000,
      );
      const updated = { ...row, source_json: sourceJson, updated_at: at } as IntakeRow;
      return json({ intake: this.viewIntake(updated), task: this.taskCompat(updated) });
    });
  }

  /** Operator step (Hub P6): read the step config from intake source JSON. */
  private intakeOperatorStep(row: IntakeRow): OperatorStep | null {
    return operatorStepOf(this.parse(row.source_json));
  }

  /** True while an operator step is configured and not yet marked done. */
  private operatorStepPending(row: IntakeRow): OperatorStep | null {
    const step = this.intakeOperatorStep(row);
    return step && step.state !== 'done' ? step : null;
  }

  /**
   * `POST /api/intakes/:id/operator-step`: operator-only. Records a new step
   * ({operator_step:{kind,command,target}}) or marks the queued step done
   * ({state:'done'}). Marking done releases the held verification run.
   */
  private async operatorStepUpdate(request: Request, intakeId: string): Promise<Response> {
    const actor = actorFrom(request);
    const body = await bodyObject(request, 8192);
    const key = this.idempotencyKey(request, body);
    if (!key) return error('idempotency_key_required', 400);
    if (!hasScope(actor, 'operator:admin')) return error('forbidden', 403);
    if (Object.keys(body).some(k => !['key', 'state', 'operator_step', 'note'].includes(k)))
      return error('invalid_operator_step', 400, 'expected {state:"done"} or {operator_step:{kind,command,target}}');
    const digest = await sha256Hex(JSON.stringify(body));
    const scope = 'intake:operator-step:' + intakeId;
    const replay = this.idempotent(scope, key, digest);
    if (replay instanceof Response) return replay;
    return this.transaction(() => {
      const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
      if (!row) return error('intake_not_found', 404);
      if (replay) return json({ intake: this.viewIntake(row), duplicate: true });
      const source = { ...((this.parse(row.source_json) as JsonRecord | null) ?? {}) };
      const at = Math.max(Date.now(), row.updated_at + 1);
      if (body.operator_step !== undefined) {
        const parsed = validateOperatorStepInput(body.operator_step);
        if (parsed.error || !parsed.step) return error('invalid_operator_step', 400, parsed.error);
        source.operator_step = { kind: parsed.step.kind, command: parsed.step.command, target: parsed.step.target, state: 'queued', queued_at: at };
        this.db.run('UPDATE intakes SET source_json=?, updated_at=? WHERE id=?', JSON.stringify(source), at, row.id);
        this.appendEvent(row.id, 'operator-step-set:' + row.id + ':' + key, actor!.id, 'operator_step_set',
          { operator_step: source.operator_step }, at);
        this.db.run('INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',
          scope, key, digest, JSON.stringify({ id: row.id }), at, at + 180 * 86400000);
        return json({ intake: this.viewIntake({ ...row, source_json: JSON.stringify(source), updated_at: at }) });
      }
      if (body.state !== 'done') return error('invalid_operator_step', 400, `state must be 'done'`);
      const step = operatorStepOf(source);
      if (!step) return error('operator_step_missing', 409, 'this intake carries no operator step');
      if (step.state === 'done') return json({ intake: this.viewIntake(row), duplicate: true });
      source.operator_step = { ...step, state: 'done', done_at: at };
      const evidence = (this.parse(row.final_evidence_json ?? '{}') as JsonRecord | null) ?? {};
      const completion = evidence.completion as CompletionRecord | undefined;
      let released = false;
      if (completion?.controlled === true && completion.verification?.state === 'pending') {
        completion.verification.next_action_at = at;
        released = true;
      }
      this.db.run('UPDATE intakes SET source_json=?, final_evidence_json=?, updated_at=? WHERE id=?',
        JSON.stringify(source), JSON.stringify({ ...evidence, ...(completion ? { completion } : {}) }), at, row.id);
      this.appendEvent(row.id, 'operator-step-done:' + row.id + ':' + key, actor!.id, 'operator_step_done',
        { operator_step: source.operator_step, ...(released ? { verification_released: true } : {}) }, at);
      this.db.run('INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',
        scope, key, digest, JSON.stringify({ id: row.id }), at, at + 180 * 86400000);
      return json({ intake: this.viewIntake({ ...row, source_json: JSON.stringify(source), updated_at: at }) });
    });
  }

  /**
   * Queue the operator step to the developer owner exactly once per intake.
   * The alert carries the exact command to run. Idempotent via the
   * `operator-step-queued:<id>` event key: replays append nothing.
   */
  private queueOperatorStepAlert(intakeId: string, sessionId: string, step: OperatorStep, now: number): boolean {
    const key = 'operator-step-queued:' + intakeId;
    if (this.db.one('SELECT event_key FROM intake_events WHERE event_key=?', key)) return false;
    const alert = {
      recipient: DEVELOPER_ALERT_RECIPIENT, kind: 'operator_step_queued',
      session_id: sessionId, operator_step: { kind: step.kind, command: step.command, target: step.target },
      command: step.command, target: step.target,
    };
    this.appendEvent(intakeId, key, COMPLETION_ACTOR, 'developer_alert_raised', alert, now);
    this.appendEvent(intakeId, 'operator-owner:' + intakeId, COMPLETION_ACTOR, 'intake_context_updated',
      {
        ...this.intakeContext(intakeId), owner: DEVELOPER_ALERT_RECIPIENT,
        current_state: `Worker criteria claimed; waiting on operator step (${step.kind} ${step.target}). Verification starts after the step is marked done.`,
        next_step: `Developer: run \`${step.command}\` (${step.kind} ${step.target}), then mark it done: hub intake operator-step ${intakeId} --state done.`,
      }, now);
    console.error('[hub2] OPERATOR_STEP_QUEUED alert=' + DEVELOPER_ALERT_RECIPIENT, JSON.stringify({ intake_id: intakeId, ...alert }));
    return true;
  }

  /** Held verification runs waiting on an operator step (verification pending, step not done). */
  private operatorStepHeldRows(now: number): IntakeRow[] {
    void now;
    return this.db.all<IntakeRow>(
      `SELECT * FROM intakes WHERE status='completed-awaiting-review'
        AND json_extract(final_evidence_json,'$.completion.controlled')=1
        AND json_extract(final_evidence_json,'$.completion.session_id')=session_id
        AND json_extract(final_evidence_json,'$.completion.verification.state')='pending'
        AND json_extract(source_json,'$.operator_step.kind') IN ('deploy','apply')
        AND COALESCE(json_extract(source_json,'$.operator_step.state'),'queued')<>'done'
        ORDER BY updated_at,id LIMIT 8`);
  }

  /** Queue alerts for held operator steps. Never touches continuations: waiting spends none. */
  private runOperatorStepQueue(now: number): void {
    for (const row of this.operatorStepHeldRows(now)) {
      const step = this.operatorStepPending(row);
      if (!step || !row.session_id) continue;
      this.transaction(() => this.queueOperatorStepAlert(row.id, row.session_id!, step, Math.max(now, row.updated_at + 1)));
    }
  }

  private operatorStepNextDeadline(): number | undefined {
    const row = this.db.one<{ due: number | null }>(
      `SELECT MIN(updated_at) AS due FROM intakes WHERE status='completed-awaiting-review'
        AND json_extract(final_evidence_json,'$.completion.controlled')=1
        AND json_extract(final_evidence_json,'$.completion.verification.state')='pending'
        AND json_extract(source_json,'$.operator_step.kind') IN ('deploy','apply')
        AND COALESCE(json_extract(source_json,'$.operator_step.state'),'queued')<>'done'
        AND NOT EXISTS(SELECT 1 FROM intake_events WHERE event_key=('operator-step-queued:'||intakes.id))`);
    return typeof row?.due === 'number' ? row.due : undefined;
  }

  /** `hub intake context`: the intake plus its most recent events, bounded. */
  private contextView(request: Request, intakeId: string): Response {
    const actor = actorFrom(request);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!row) return error('intake_not_found', 404);
    if (!this.canReadIntake(actor, row) && !(this.isWorkerParent(actor, row) && hasScope(actor, 'intake:read'))) return this.intakeReadDenied(row);
    const rows = this.db.all<IntakeEventRow>('SELECT seq, actor_id, kind, body_json, at FROM intake_events WHERE task_id = ? ORDER BY seq DESC LIMIT 50', intakeId).reverse();
    const waiting=this.db.one<{wake_at_ms:number}>(`SELECT CAST(json_extract(e.body_json,'$.wake_at_ms') AS INTEGER) AS wake_at_ms FROM intake_events e
      WHERE e.task_id=? AND e.kind='session_wake_updated' AND json_extract(e.body_json,'$.wake_state')='pending'
      AND json_extract(e.body_json,'$.wake_at_ms')>? AND NOT EXISTS(SELECT 1 FROM intake_events n WHERE n.task_id=e.task_id
        AND n.kind IN ('session_wake_updated','session_wake_missed') AND n.seq>e.seq AND json_extract(n.body_json,'$.wake_id')=json_extract(e.body_json,'$.wake_id'))
      AND json_extract(e.body_json,'$.session_id')=? ORDER BY wake_at_ms LIMIT 1`,intakeId,Date.now(),row.session_id);
    return json({ intake: this.viewIntake(row), task: this.taskCompat(row),...(waiting?{waiting_until:new Date(waiting.wake_at_ms).toISOString()}:{}),
      events: rows.map(r => ({ seq: r.seq, actor_id: r.actor_id, kind: r.kind, at: r.at, body: this.parse(r.body_json) })) });
  }

  /** Hub1-shaped `POST /events` ({key,note}|{key,event}) mapped onto Hub2 append (note text or evidence object). */
  private async eventsCompat(request: Request, intakeId: string): Promise<Response> {
    const body = await bodyObject(request.clone(), 16384);
    const mapped: JsonRecord = { key: body.key };
    const event = body.event as JsonRecord | undefined;
    if (typeof body.note === 'string') mapped.note = body.note;
    else if (event && typeof event === 'object' && !Array.isArray(event)) {
      const text = typeof event.text === 'string' ? event.text : typeof event.note === 'string' ? event.note : undefined;
      if (event.kind === 'note' && text && Object.keys(event).every(k => ['kind', 'text', 'note'].includes(k))) mapped.note = text;
      else { mapped.evidence = event; }
    }
    return await this.appendIntake(new Request(request.url, { method: 'POST', headers: request.headers, body: JSON.stringify(mapped) }), intakeId);
  }

  private async assignmentBlockers(request: Request, intake: IntakeRow): Promise<string[]> {
    const checks = await Promise.all(this.relations.prerequisites(intake.id).map(async dependency => {
      if (dependency.project === intake.project) {
        const row = this.db.one<IntakeRow>('SELECT status FROM intakes WHERE id=?', dependency.intake_id);
        return row?.status === 'accepted' ? null : dependency.intake_id;
      }
      const peer = this.env.PROJECTS.get(this.env.PROJECTS.idFromName(dependency.project));
      const response = await peer.fetch(new Request('https://project.internal/api/intakes/' + encodeURIComponent(dependency.intake_id),
        { headers: request.headers }));
      if (response.status >= 500) throw new HttpError('dependency_check_unavailable', 503);
      if (!response.ok) return dependency.intake_id;
      const view = await response.json() as { intake?: { status?: string } };
      return view.intake?.status === 'accepted' ? null : dependency.intake_id;
    }));
    return checks.filter((id): id is string => id !== null);
  }

  private async continueCompat(request: Request, intakeId: string): Promise<Response> {
    const actor = actorFrom(request), body = await bodyObject(request, 4096);
    const key = this.idempotencyKey(request, body);
    if (!key) return error('idempotency_key_required', 400);
    if (Object.keys(body).some(field => field !== 'key' && field !== 'expected_version')) return error('unknown_intake_field', 400);
    if (!Number.isSafeInteger(body.expected_version)) return error('invalid_expected_version', 400);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
    if (!row) return error('intake_not_found', 404);
    if (!this.canProject(actor, row.project, 'intake:write')) return forbiddenScope('intake:write');
    const scope = 'intake:continue:' + intakeId;
    const digest = await sha256Hex(JSON.stringify(body.expected_version));
    const blockers = row.updated_at === body.expected_version && (row.status === 'open' || this.retryableFailure(row))
      ? await this.assignmentBlockers(request, row) : [];
    return this.transaction(() => {
      const current = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
      if (!current) return error('intake_not_found', 404);
      const replay = this.idempotent(scope, key, digest);
      if (replay instanceof Response) return replay;
      if (replay) return json({ ...replay, duplicate: true });
      if (current.updated_at !== body.expected_version) return error('intake_version_conflict', 409);
      if (current.status !== 'open' && !this.retryableFailure(current)) return error('continuation_not_ready', 409);
      if (blockers.length) return json({ error: 'intake_dependencies_unresolved', blocked_by: blockers }, 409);
      const at = Math.max(Date.now(), current.updated_at + 1);
      this.db.run('UPDATE intakes SET updated_at=? WHERE id=?', at, intakeId);
      this.appendEvent(intakeId, 'continue:' + intakeId + ':' + key, actor!.id, 'continuation', { evidence: 'recorded_active_not_started' }, at);
      const updated = { ...current, updated_at: at };
      const result = { task: this.taskCompat(updated), continuation: 'active', session_started: false };
      this.db.run('INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES (?,?,?,?,?,?)',
        scope, key, digest, JSON.stringify(result), at, at + 180 * 86400000);
      return json(result);
    });
  }

  private async assignCompat(request: Request, intakeId: string): Promise<Response> {
    const body = await bodyObject(request, 65_536);
    if (typeof body.expected_version !== 'number' || !Number.isSafeInteger(body.expected_version) || body.expected_version < 0)
      return error('invalid_expected_version', 400);
    if (!body.session || typeof body.session !== 'object' || Array.isArray(body.session)) return error('invalid_assignment_session', 400);
    const session = body.session as JsonRecord;
    if (session.mode !== 'headless' && session.mode !== 'interactive') return error('invalid_assignment_mode', 400);
    if (session.force !== undefined && typeof session.force !== 'boolean') return error('invalid_force', 400);
    if (session.force === true && !hasScope(actorFrom(request), 'operator:admin')) return forbiddenScope('operator:admin');
    if (session.parent_id !== undefined) return error('assignment_parent_unsupported', 400);
    if (session.mode === 'interactive' && session.brief !== undefined) return error('interactive_brief_unsupported', 400);
    if (session.brief !== undefined && typeof session.brief !== 'string') return error('invalid_prompt', 400);
    let provenance: JsonRecord | undefined;
    if (body.provenance !== undefined) {
      if (!body.provenance || typeof body.provenance !== 'object' || Array.isArray(body.provenance))
        return error('invalid_assignment_provenance', 400);
      const { type, reference, timestamp } = body.provenance as JsonRecord;
      if (typeof type !== 'string' || !['chat', 'voice', 'forwarded', 'unknown'].includes(type)
        || [reference, timestamp].some(value => value != null && (typeof value !== 'string' || value.length > 1024)))
        return error('invalid_assignment_provenance', 400);
      provenance = { type, reference, timestamp };
    }
    const context: JsonRecord = {};
    for (const field of ['current_state', 'next_step', 'owner']) {
      if (body[field] === undefined) continue;
      if (body[field] !== null && (typeof body[field] !== 'string' || new TextEncoder().encode(body[field] as string).length > 8192))
        return error('invalid_intake_context', 400);
      context[field] = body[field];
    }
    let workspace = session.workspace;
    if (session.cwd !== undefined) {
      if (typeof workspace !== 'string' || !/^(?:\/|[A-Za-z]:[\\/])/.test(workspace)
        || typeof session.cwd !== 'string' || !session.cwd.split(/[\\/]/).every(part => part && part !== '..' && !part.includes(':')))
        return error('invalid_assignment_cwd', 400, 'use an absolute target-host --workspace when passing a relative --cwd');
      workspace = workspace.replace(/[\\/]$/, '') + '/' + session.cwd;
    }
    const launch = { key: body.key, workspace, interactive: session.mode === 'interactive', prompt: session.brief,
      tier: session.tier, engine: session.engine, machine_id: session.machine, override_reason: session.engine_override_reason,
      ...(session.cwd !== undefined ? { exact_cwd: true } : {}) };
    const result = await this.startIntake(new Request(request.url, { method: 'POST', headers: request.headers, body: JSON.stringify(launch) }),
      intakeId, undefined, { expected_version: body.expected_version, force: session.force === true,
        provenance,
        ...(Object.keys(context).length ? { context } : {}), launch });
    if (!result.ok) return result;
    const start = await result.json() as { session: JsonRecord };
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId)!;
    return json({ ...start, task: this.taskCompat(row),
      assigned_session: { hub_session_id: start.session.id, linkage: 'hub_session' } }, result.status);
  }

  /** Hub1-shaped `POST /tasks/:id` ({key,status,expected_version,reason,...}) mapped onto Hub2 edit; `done` closes. */
  private async updateCompat(request: Request, intakeId: string): Promise<Response> {
    const body = await bodyObject(request.clone(), 16384);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!row) return error('intake_not_found', 404);
    const supported = ['key', 'expected_version', 'title', 'priority', 'acceptance_criteria', 'status', 'reason', 'note', 'outcome', 'superseded_by', 'force', 'verification', 'project', 'code_task', 'ui', 'paths', 'changed_files', 'parent_intake_id', ...INTAKE_CONTEXT_FIELDS];
    if (Object.keys(body).some(field => !supported.includes(field))) return error('unknown_intake_field', 400);
    const mapped: JsonRecord = { key: body.key };
    if (body.expected_version !== undefined) {
      if (typeof body.expected_version !== 'number' || !Number.isSafeInteger(body.expected_version) || body.expected_version < 0) {
        return error('invalid_expected_version', 400);
      }
      mapped.expected_updated_at = body.expected_version;
    }
    if (body.note !== undefined && (typeof body.note !== 'string' || !body.note.trim() || body.note.length > 4000)) {
      return error('invalid_intake_edit', 400);
    }
    for (const field of ['title', 'priority', 'acceptance_criteria', 'project', 'code_task', 'ui', 'paths', 'changed_files', 'parent_intake_id', ...INTAKE_CONTEXT_FIELDS]) if (body[field] !== undefined) mapped[field] = body[field];
    if (body.force === true) mapped.force = true;
    if (body.status !== undefined) {
      const forceClose = body.force === true || body.outcome === 'closed_unverified';
      const unverifiedSession = row.session_id !== null && row.status !== 'completed-awaiting-review' && !forceClose;
      const isCancelled = ['cancelled', 'canceled'].includes(String(body.status));
      const isSuperseded = String(body.status) === 'superseded' || typeof body.superseded_by === 'string';
      if (isCancelled) mapped.archive_reason = 'cancelled';
      else if (isSuperseded) mapped.archive_reason = 'superseded';
      // A cancelled or superseded intake is archived (never deleted); the replacement id stays in the note.
      mapped.status = body.status === 'done' || body.status === 'closed'
        ? (row.status === 'completed-awaiting-review' || unverifiedSession ? 'accepted' : 'archived')
        : ['cancelled', 'canceled', 'superseded'].includes(String(body.status)) ? 'archived' : body.status;
    }
    if (body.superseded_by !== undefined && (typeof body.superseded_by !== 'string' || !/^[A-Za-z0-9._:-]{6,128}$/.test(body.superseded_by))) return error('invalid_superseded_by', 400);
    const why = [body.outcome, body.superseded_by ? `superseded by ${body.superseded_by}` : undefined, body.reason, body.note].filter(v => typeof v === 'string' && v).join(': ');
    if (why) mapped.note = why.slice(0, 4000);
    return await this.editIntake(new Request(request.url, { method: 'PATCH', headers: request.headers, body: JSON.stringify(mapped) }), intakeId);
  }

  private history(request: Request, intakeId: string): Response {
    const actor = actorFrom(request);
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!intake) return error('intake_not_found', 404);
    if (!this.canReadIntake(actor, intake) && !(this.isWorkerParent(actor, intake) && hasScope(actor, 'intake:read'))) return this.intakeReadDenied(intake);
    const rawAfter = new URL(request.url).searchParams.get('after') || '0';
    const after = Number(rawAfter);
    if (!Number.isSafeInteger(after) || after < 0) return error('invalid_cursor', 400);
    const rawLimit = new URL(request.url).searchParams.get('limit');
    // Absent limit keeps the historical page size; a present limit must be a plain decimal integer in 1..100.
    const limit = rawLimit === null ? 100 : /^[0-9]{1,3}$/.test(rawLimit) ? Number(rawLimit) : 0;
    if (limit < 1 || limit > 100) return error('invalid_limit', 400);
    const rows = this.db.all<IntakeEventRow>(
      'SELECT seq, actor_id, kind, body_json, at FROM intake_events WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?', intakeId, after, limit + 1,
    );
    const hasMore = rows.length > limit;
    const page = rows.slice(0, limit).map(row => ({ seq: row.seq, actor_id: row.actor_id, kind: row.kind, at: row.at, body: this.parse(row.body_json) }));
    return json({ events: page, next: hasMore ? page[page.length - 1]?.seq : null });
  }

  /**
   * Archive an intake that never carried work. `hub sessions start` creates an intake and then starts it;
   * when that start is refused the intake would stay open forever. The fence is atomic and strict: only an
   * `open` intake with no session, no host, no dispatch saga and no event besides its creation is discarded.
   * Internal to the session-start path (the public router does not expose it).
   */
  private async discardUnused(request: Request, intakeId: string): Promise<Response> {
    const actor = actorFrom(request), body = await bodyObject(request, 4096), key = this.idempotencyKey(request, body);
    if (!key || typeof body.reason !== 'string' || !body.reason.trim() || body.reason.length > 200) return error('invalid_discard', 400);
    const reason = body.reason.trim(), eventKey = 'discard:' + intakeId + ':' + key;
    return this.transaction(() => {
      const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
      if (!row) return error('intake_not_found', 404);
      if (!this.canProject(actor, row.project, 'intake:write')) return error('forbidden', 403);
      if (this.db.one('SELECT seq FROM intake_events WHERE event_key=?', eventKey))
        return json({ discarded: row.status === 'archived', duplicate: true, intake: { id: row.id, status: row.status } });
      const used = row.status !== 'open' || row.session_id !== null || row.assigned_machine_id !== null
        || !!this.db.one('SELECT operation_id FROM dispatch_sagas WHERE intake_id=? LIMIT 1', row.id)
        || !!this.db.one("SELECT seq FROM intake_events WHERE task_id=? AND kind<>'created' LIMIT 1", row.id);
      if (used) return error('intake_in_use', 409);
      const at = Date.now();
      this.db.run("UPDATE intakes SET status='archived',updated_at=? WHERE id=? AND status='open' AND session_id IS NULL", at, row.id);
      this.appendEvent(row.id, eventKey, actor!.id, 'intake_updated', { status: 'archived', note: reason }, at);
      return json({ discarded: true, intake: { id: row.id, status: 'archived' } });
    });
  }

  private async appendIntake(request:Request,intakeId:string):Promise<Response>{
    const actor=actorFrom(request),body=await bodyObject(request,16384),key=this.idempotencyKey(request,body);
    if(!key||Object.keys(body).some(k=>!['key','note','evidence'].includes(k)))return error('invalid_append',400);
    // A record the CLI wrapped twice ({evidence:{evidence:{kind}}}) is stored as written by its author.
    if(body.evidence!==undefined)body.evidence=unwrapEvidence(body.evidence);
    if(body.note!==undefined&&(typeof body.note!=='string'||!body.note.trim()||body.note.length>4000)||body.evidence!==undefined&&(!body.evidence||typeof body.evidence!=='object'||Array.isArray(body.evidence)||!Object.keys(body.evidence).length)||body.note===undefined&&body.evidence===undefined)return error('invalid_append',400);
    const digest=await sha256Hex(JSON.stringify([body.note??null,body.evidence??null])),eventKey='append:'+intakeId+':'+key;
    return this.transaction(()=>{
      const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);if(!intake)return error('intake_not_found',404);
      if(!actor||!hasScope(actor,'operator:admin')&&!((actor.resource_id===intake.id||this.isWorkerParent(actor,intake)||this.isOrchestratorChild(actor,intake))&&hasScope(actor,'intake:append')))
        return forbiddenScope('intake:append',`append to intake ${intake.id} needs intake:append on that intake, its child-intake worker session, its parent orchestrator session, or operator:admin`);
      // A completion claim may come only from that session itself or an operator.
      const claimKind=(body.evidence as JsonRecord|undefined)?.kind;
      // A child's session reports progress to its parent; it never writes records the parent's gates read.
      if(!hasScope(actor,'operator:admin')&&actor.resource_id!==intake.id&&claimKind!==undefined
        &&['merge_gate','exit_git_state','pr_resolution','task_complete','session_finished','task_blocked','acceptance_verification',PR_OPENED_KIND].includes(String(claimKind)))
        return forbiddenScope('operator:admin',`a child-intake worker session may append notes and evidence to parent ${intake.id}, not ${String(claimKind)} records`);
      const claimed=['task_complete','session_finished'].includes(String(claimKind))?(body.evidence as JsonRecord).session_id:undefined;
      if(claimed!==undefined&&!hasScope(actor,'operator:admin')&&actor.id!=='session:'+String(claimed))return error('completion_claim_forbidden',403);
      if(claimed!==undefined&&intake.session_id!==claimed)return error('completion_claim_stale',409);
      if(claimKind===PR_OPENED_KIND){
        const problem=prOpenedShapeError(body.evidence);
        if(problem)return error('invalid_pr_opened',400,problem);
        const prSession=(body.evidence as JsonRecord).session_id;
        if(!hasScope(actor,'operator:admin')){
          if(typeof prSession!=='string'||actor.id!=='session:'+prSession)return error('pr_opened_forbidden',403);
          if(intake.session_id!==prSession)return error('pr_opened_stale',409);
        }
      }
      if(claimKind==='task_complete'||claimKind==='session_finished'){
        const unmerged=this.openRecordedPrs(intake.id);
        if(unmerged.length)return error('pr_not_merged',409,prClaimRefusal(unmerged));
      }
      const blockedBy=(body.evidence as JsonRecord|undefined)?.kind==='task_blocked'?(body.evidence as JsonRecord).session_id:undefined;
      if(blockedBy!==undefined&&!hasScope(actor,'operator:admin')&&actor.id!=='session:'+String(blockedBy))return error('blocker_record_forbidden',403);
      if(blockedBy!==undefined&&intake.session_id!==blockedBy)return error('blocker_record_stale',409);
      const verdict=(body.evidence as JsonRecord|undefined)?.kind==='acceptance_verification'?(body.evidence as JsonRecord).session_id:undefined;
      if(verdict!==undefined){
        if(!hasScope(actor,'operator:admin')&&actor.id!=='session:'+String(verdict))return error('verification_record_forbidden',403);
        if(intake.session_id!==verdict)return error('verification_record_stale',409);
        const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',String(verdict),intake.id);
        if(!saga||(this.parse(saga.routing_json) as JsonRecord|null)?.acceptance_verification!==true)return error('verification_record_forbidden',403);
        const criteria=this.parse(intake.acceptance_criteria_json);
        if(!verificationVerdict(body.evidence,String(verdict),Array.isArray(criteria)?criteria.length:0))
          return error('invalid_verification_record',400,verdictProblem(body.evidence,String(verdict),Array.isArray(criteria)?criteria.length:0));
      }
      if(claimKind==='merge_gate'){
        const problem=mergeEvidenceShapeError(body.evidence);
        if(problem)return error('invalid_merge_evidence',400,problem);
      }
      if(claimKind==='exit_git_state'){
        const problem=exitGitStateShapeError(body.evidence);
        if(problem)return error('invalid_exit_git_state',400,problem);
      }
      if(claimKind==='pr_resolution'){
        const problem=prResolutionShapeError(body.evidence);
        if(problem)return error('invalid_pr_resolution',400,problem);
      }
      if(claimKind==='design_review'){
        const problem=designReviewEvidenceShapeError(body.evidence);
        if(problem)return error('invalid_design_review_evidence',400,problem);
      }
      const previous=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE event_key=?',eventKey);
      if(previous)return (JSON.parse(previous.body_json) as JsonRecord).request_digest===digest?json({appended:true,duplicate:true,intake_id:intakeId}):error('idempotency_conflict',409);
      this.appendEvent(intake.id,eventKey,actor.id,'worker_append',{...(body.note?{note:body.note}:{}),...(body.evidence?{evidence:body.evidence}:{}),request_digest:digest},Date.now());
      return json({appended:true,intake_id:intake.id},201);
    });
  }

  /** Agent-facing completion event. It is explicitly session-scoped and has
   * the same full-criteria proof requirements as the legacy task_complete. */
  private async amendIntake(request:Request,intakeId:string):Promise<Response>{
    const actor=actorFrom(request),body=await bodyObject(request,65_536),key=this.idempotencyKey(request,body);
    if(!key)return error('idempotency_key_required',400);
    if(body.criterion!==undefined&&body.acceptance_criteria===undefined)body.acceptance_criteria=[body.criterion];
    normalizeCriteria(body);
    const allowed=['key','acceptance_criteria','criterion','note','ask_id','reason','provenance'];
    if(Object.keys(body).some(k=>!allowed.includes(k)))return error('invalid_amendment',400,'unknown field in amend payload');
    let addedCriteria:string[]=[];
    if(body.acceptance_criteria!==undefined){
      if(!Array.isArray(body.acceptance_criteria)||body.acceptance_criteria.length<1)return error('invalid_amendment',400,'acceptance_criteria must be a non-empty list');
      for(let i=0;i<body.acceptance_criteria.length;i++){
        const item=body.acceptance_criteria[i];
        if(typeof item!=='string'||!item.trim())return error('acceptance_criterion_empty',400,`amended criterion ${i+1} must be non-empty text`);
        if(item.length>ACCEPTANCE_CRITERION_MAX_CHARS)return error('acceptance_criterion_too_long',400,`amended criterion ${i+1} exceeds ${ACCEPTANCE_CRITERION_MAX_CHARS} characters`);
        addedCriteria.push(item.trim());
      }
    }
    const note=typeof body.note==='string'?body.note.trim():undefined;
    if(body.note!==undefined&&(typeof body.note!=='string'||!note||new TextEncoder().encode(note).byteLength>8192))
      return error('invalid_amendment',400,'note must be a non-empty string up to 8192 bytes');
    if(addedCriteria.length===0&&note===undefined)return error('invalid_amendment',400,'provide acceptance_criteria or note');
    const askId=typeof body.ask_id==='string'&&body.ask_id.trim()?body.ask_id.trim():undefined;
    if(body.ask_id!==undefined&&(!askId||askId.length>64))return error('invalid_amendment',400,'invalid ask_id');
    const reason=typeof body.reason==='string'&&body.reason.trim()?body.reason.trim():undefined;
    if(body.reason!==undefined&&(!reason||reason.length>1000))return error('invalid_amendment',400,'invalid reason');
    if(body.provenance!==undefined&&(typeof body.provenance!=='object'||body.provenance===null||Array.isArray(body.provenance)))
      return error('invalid_amendment',400,'provenance must be a JSON object');
    const digest=await sha256Hex(JSON.stringify({addedCriteria,note:note??null,askId:askId??null,reason:reason??null,provenance:body.provenance??null}));
    const scope='intake:amend:'+intakeId,replay=this.idempotent(scope,key,digest);
    if(replay instanceof Response)return replay;
    const result=this.transaction(()=>{
      const row=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
      if(!row)return error('intake_not_found',404);
      if(!this.canProject(actor,row.project,'intake:write'))return error('forbidden',403);
      if(replay){
        const source=this.parse(row.source_json) as JsonRecord|null;
        return json({intake:this.viewIntake(row),ac_revision:this.acRevision(source),added_criteria:addedCriteria,duplicate:true});
      }
      if(['accepted','archived'].includes(row.status))return error('intake_closed',409,`cannot amend ${row.status} intake`);
      const parsedCriteria=this.parse(row.acceptance_criteria_json);
      const existingCriteria=Array.isArray(parsedCriteria)?parsedCriteria.filter((c:unknown):c is string=>typeof c==='string'):[];
      const nextCriteria=[...existingCriteria,...addedCriteria];
      if(nextCriteria.length>ACCEPTANCE_CRITERIA_MAX_COUNT)
        return error('acceptance_criteria_too_many',400,`${nextCriteria.length} criteria; max ${ACCEPTANCE_CRITERIA_MAX_COUNT}`);
      const sourceObj={...((this.parse(row.source_json) as JsonRecord|null)??{})};
      const nextRevision=this.acRevision(sourceObj)+1;
      sourceObj.ac_revision=nextRevision;
      const at=Date.now();
      const provenance:JsonRecord={
        ...(body.provenance&&typeof body.provenance==='object'&&!Array.isArray(body.provenance)?body.provenance as JsonRecord:{}),
        actor_id:actor!.id,actor_kind:actor!.kind,
        ...(askId?{ask_id:askId}:{}),...(reason?{reason}:{}),at,
      };
      this.db.run('UPDATE intakes SET acceptance_criteria_json=?,source_json=?,updated_at=? WHERE id=?',
        JSON.stringify(nextCriteria),JSON.stringify(sourceObj),at,row.id);
      this.appendEvent(row.id,'amend:'+row.id+':'+key,actor!.id,'intake_amended',{
        revision:nextRevision,added_criteria:addedCriteria,...(note?{note}:{}),provenance,
        previous_count:existingCriteria.length,new_count:nextCriteria.length,request_digest:digest,
      },at);
      this.db.run('INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',
        scope,key,digest,JSON.stringify({id:row.id,revision:nextRevision}),at,at+180*86400000);
      const updated=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id)!;
      return {response:json({intake:this.viewIntake(updated),ac_revision:nextRevision,added_criteria:addedCriteria},200),
        session_id:row.status==='running'?row.session_id:null,machine_id:row.assigned_machine_id,nextRevision,updated};
    });
    if(result instanceof Response)return result;
    if(result.session_id&&result.machine_id){
      // Best-effort notify running session (interactive sessions receive send; headless sessions poll hub intake show).
      try{
        const text=`[Hub intake ${intakeId} amended to ac_revision ${result.nextRevision}] `
          +(addedCriteria.length?`Added ${addedCriteria.length} criterion(a). `:'')
          +(note?`Note: ${note.slice(0,400)} `:'')
          +`Run \`hub intake show ${intakeId}\` to read the updated acceptance criteria.`;
        await this.env.MACHINES.get(this.env.MACHINES.idFromName(result.machine_id)).fetch(
          `https://machine.internal/api/sessions/${encodeURIComponent(result.session_id)}/commands`,
          {method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},
            body:JSON.stringify({kind:'send',key:`amend-notify-${intakeId}-${result.nextRevision}`,text})});
      }catch{}
    }
    return result.response;
  }

  private async sessionFinished(request:Request,intakeId:string):Promise<Response>{
    const body=await bodyObject(request,16384),key=this.idempotencyKey(request,body);
    if(!key||Object.keys(body).some(k=>!['key','kind','session_id','summary','acceptance','changed_files'].includes(k)))return error('invalid_session_finished',400);
    const changedNorm=normalizePathList(body.changed_files,'changed_files');
    if(changedNorm.error)return error('invalid_changed_files',400,changedNorm.error);
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
    if(!intake)return error('intake_not_found',404);
    if(!['queued','running'].includes(intake.status)||intake.session_id!==body.session_id)return error('session_finish_stale',409);
    const unmerged=this.openRecordedPrs(intake.id);
    if(unmerged.length)return error('pr_not_merged',409,prClaimRefusal(unmerged));
    const designEvents=this.designGateEvents(intake.id);
    const parsedCriteria=this.parse(intake.acceptance_criteria_json);
    const currentCriteria=Array.isArray(parsedCriteria)?parsedCriteria.filter((c:unknown):c is string=>typeof c==='string'):[];
    const source=(this.parse(intake.source_json) as JsonRecord|null)??{};
    const uiCheck=detectUiTask({
      project:intake.project,title:intake.title,text:intake.text,acceptance_criteria:currentCriteria,
      ui:typeof source.ui_explicit==='boolean'?source.ui_explicit:undefined,
      code_task:codeTask(source),
      changed_files:[...(changedNorm.paths??[]),...extractChangedFilesFromEvents(designEvents)],
    });
    const ensured=ensureDesignAc(currentCriteria,uiCheck.ui,ACCEPTANCE_CRITERIA_MAX_COUNT);
    if(ensured.added){
      const at=Date.now(),nextSource={...source,ui_task:true,ui_reasons:uiCheck.reasons};
      this.db.run('UPDATE intakes SET acceptance_criteria_json=?,source_json=?,updated_at=? WHERE id=?',JSON.stringify(ensured.criteria),JSON.stringify(nextSource),at,intake.id);
      this.appendEvent(intake.id,'design-ac-auto:'+intake.id+':'+key,COMPLETION_ACTOR,'design_ac_auto_added',{reasons:uiCheck.reasons,acceptance_criteria:ensured.criteria},at);
    }
    const criteria=ensured.criteria;
    if(body.kind==='session_finished'&&typeof body.session_id==='string'&&Array.isArray(body.acceptance)&&body.acceptance.length!==criteria.length){
      const rev=this.acRevision(source);
      if(rev>1||this.acAmendments(intake.id).length>0){
        return error('acceptance_criteria_amended',409,`intake has ${criteria.length} acceptance criteria (ac_revision ${rev}), got ${body.acceptance.length}; run \`hub intake show ${intakeId}\` and satisfy all criteria before finishing`);
      }
    }
    if(body.kind!=='session_finished'||typeof body.session_id!=='string'
      ||!completionClaim(body,body.session_id,criteria.length))return error('invalid_session_finished',400);
    // Unmerged-work gate (AC1, intake d1f280b9): a worker that reports local
    // commits on no remote ref, or an open/red/conflicting PR, cannot finish.
    // Push first and re-record the state, or record a pr_resolution naming the
    // superseding work. Intakes with no recorded state stay fail-open for old
    // workers; the merge gate still decides acceptance.
    if(this.gateRequired(intake)){
      const gitState=this.latestExitGitState(intake.id);
      if(gitState){
        const problems=unmergedProblems(gitState);
        if(problems.length)return error('unmerged_work_pending',409,JSON.stringify({problems,
          next_step:'Push local commits and merge the PR (or record a pr_resolution with the superseding commit), then re-record exit_git_state with hub intake append and finish again.'}));
      }
    }
    if(uiCheck.ui){
      const gate=evaluateDesignGate({
        ui:true,
        artifacts:this.relations.artifacts(intake.id) as Array<{name?:string;media_type?:string}>,
        events:[{evidence:body},...designEvents],
      });
      if(!gate.ok)return error('design_review_required',409,JSON.stringify({problems:gate.problems,reasons:uiCheck.reasons,design_ac_added:ensured.added}));
    }
    const actor=actorFrom(request);
    const mapped={key,evidence:body};
    return await this.appendIntake(new Request(request.url,{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify(mapped)}),intakeId);
  }

  /** Accept one bounded CLI-collected GitHub observation, including failures;
   * failed observations stay visible and keep code work from being accepted.
   * Post-finish auto-close: when the new evidence satisfies the gate and the
   * intake was only merge-blocked (the verifier already passed every
   * criterion), Hub accepts it at once instead of waiting for an operator. */
  private async mergeEvidence(request:Request,intakeId:string):Promise<Response>{
    const body=await bodyObject(request,16384),key=this.idempotencyKey(request,body);
    if(!key||Object.keys(body).some(k=>!['key','evidence'].includes(k))||!body.evidence)return error('invalid_merge_evidence',400);
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
    if(!intake)return error('intake_not_found',404);
    if(!codeTask(this.parse(intake.source_json)))return error('merge_gate_not_required',409);
    const problem=mergeEvidenceShapeError(body.evidence);
    if(problem)return error('invalid_merge_evidence',400,problem);
    const actor=actorFrom(request);
    const recorded=await this.appendIntake(new Request(request.url,{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify({key,evidence:body.evidence})}),intakeId);
    if(recorded.ok&&this.autoAcceptMergeGateOnly(intakeId))await this.resolveIntakeAttention(intakeId,'intake_closed');
    return recorded;
  }

  /** Commit-based auto-close for the merge_gate_only lane: the verifier passed
   * every acceptance criterion and only the merge gate blocked acceptance.
   * Once fresh merge evidence satisfies the gate, the intake is accepted
   * without another verifier round and without an operator `done`. The
   * verification record is resolved to passed: its criteria all held, and Hub
   * itself just validated the gate that had blocked it. An intake reopened to
   * `open` after that failure is released the same way while no session is
   * live on it. */
  private autoAcceptMergeGateOnly(intakeId:string):boolean{
    try{
      let accepted=false;
      this.transaction(()=>{
        const row=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
        if(!row||!(row.status==='failed'||row.status==='open'&&this.intakeIdle(row.id)))return;
        const evidence=(this.parse(row.final_evidence_json??'{}') as JsonRecord|null)??{};
        const completion=evidence.completion as CompletionRecord|undefined;
        if(!this.onlyMergeBlocked(row,completion)
          ||row.status==='open'&&!this.currentReopenedVerdict(row,completion))return;
        if(!this.intakeMergeGate(row).ok)return;
        const at=Math.max(Date.now(),row.updated_at+1);
        if(completion?.verification){
          completion.verification={...completion.verification,state:'passed',next_action_at:null};
          delete (completion.verification as {gaps?:string[]}).gaps;
          delete (completion.verification as {last_reason?:string|null}).last_reason;
        }
        this.db.run("UPDATE intakes SET status='accepted',final_evidence_json=?,updated_at=? WHERE id=? AND status=?",
          JSON.stringify({...evidence,completion}),at,row.id,row.status);
        this.appendEvent(row.id,'auto-accept-merge-gate:'+row.id,COMPLETION_ACTOR,'intake_updated',
          {status:'accepted',note:'Hub auto-accepted: the merge gate is satisfied after recorded merge evidence; independent verification had already passed every criterion (merge_gate_only).'},at);
        accepted=true;
      });
      return accepted;
    }catch{/* fail-closed: the gate simply stays until an operator accepts */return false;}
  }

  /** `hub intake merge-state`: the programmatic merge gate of one intake, as
   * Hub evaluates it on acceptance. Readable by intake readers (operators and
   * the intake's own worker credential). */
  private mergeState(request:Request,intakeId:string):Response{
    const actor=actorFrom(request);
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
    if(!intake)return error('intake_not_found',404);
    if(!this.canReadIntake(actor,intake)&&!(this.isWorkerParent(actor,intake)&&hasScope(actor,'intake:read')))return this.intakeReadDenied(intake);
    const gate=this.intakeMergeGate(intake);
    const recorded=this.recordedIntakePrs(intake.id);
    const openKeys=new Set(this.unmergedRecordedPrs(intake.id).map(pr=>pr.repo.toLowerCase()+'#'+pr.number));
    const recordedPrsView=recorded.map(pr=>({repo:pr.repo,number:pr.number,pr_url:pr.pr_url,
      merged:!openKeys.has(pr.repo.toLowerCase()+'#'+pr.number)}));
    const completion=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)?.completion as CompletionRecord|undefined;
    const landedCloseSweep=readSweepMarker(intake.final_evidence_json)??null;
    const unmergedSweep=readUnmergedSweepMarker(intake.final_evidence_json)??null;
    const gitState=this.latestExitGitState(intake.id);
    const unmergedProblemsFound=gitState?unmergedProblems(gitState):[];
    const resolutions=this.prResolutionRecords(intake.id);
    const lastClaim=this.latestCompletionClaim(intake.id);
    const gitReference=lastClaim?completionGitReference(lastClaim.summary,lastClaim.acceptance):{ok:false};
    return json({intake_id:intake.id,project:intake.project,status:intake.status,code_task:gate.required,
      merge_gate:{required:gate.required,ok:gate.ok,problems:gate.problems,evidence:gate.evidence??null},
      recorded_prs:recordedPrsView,
      ...(landedCloseSweep?{landed_sweep:landedCloseSweep}:{}),
      ...(unmergedSweep?{unmerged_sweep:unmergedSweep}:{}),
      unmerged:{exit_git_state_recorded:!!gitState,problems:unmergedProblemsFound,
        ...(gitState?{state:gitState}:{}),
        resolutions:resolutions.map(r=>({pr_url:r.pr_url,resolution:r.resolution,reason:r.reason}))},
      git_reference:gitReference,
      verification:completion?.verification?{state:completion.verification.state,attempts:completion.verification.attempts,
        ...(completion.verification.gaps?{gaps:completion.verification.gaps}:{}),...(completion.verification.last_reason?{last_reason:completion.verification.last_reason}:{})}:null,
      next_step:!gate.required?'Not a code intake: no merge evidence is required.'
        :gate.ok?'Merge gate satisfied.':`Push the work straight to origin/main with a fast-forward push (no PR; every commit must carry a 'Hub-Task: ${intake.id}' trailer), wait for green checks on the exact SHA, then run hub intake merge-check ${intake.id} --sha <full SHA>. Only when the intake explicitly requests a PR: merge the PR to main with green checks for its exact head, then run hub intake merge-check ${intake.id} --pr <PR URL>.`});
  }

  /** True when no dispatch of the intake is live. */
  private intakeIdle(intakeId:string):boolean{
    return !this.db.one("SELECT 1 FROM dispatch_sagas WHERE intake_id=? AND state<>'complete' LIMIT 1",intakeId);
  }

  /** A prior verdict still covers a reopened intake if its criteria are unchanged. */
  private currentReopenedVerdict(intake:IntakeRow,completion:CompletionRecord|undefined):boolean{
    return !!completion&&completion.session_id===intake.session_id&&this.verifierCriteriaUnchanged(intake,completion.session_id);
  }

  private verifierCriteriaUnchanged(intake:IntakeRow,sessionId:string):boolean{
    const verifier=this.db.one<{seq:number}>(`SELECT seq FROM intake_events WHERE task_id=?
      AND kind='session_start_requested'
      AND json_extract(body_json,'$.session_id')=? ORDER BY seq DESC LIMIT 1`,intake.id,sessionId);
    if(!verifier)return false;
    if(this.db.one(`SELECT 1 FROM intake_events WHERE task_id=? AND seq>?
      AND kind IN ('intake_amended','design_ac_auto_added') LIMIT 1`,intake.id,verifier.seq))return false;
    const criteriaEdit=this.db.one<{criteria:string}>(`SELECT json_extract(body_json,'$.acceptance_criteria_json') AS criteria
      FROM intake_events WHERE task_id=? AND seq<? AND kind='intake_updated'
      AND json_type(body_json,'$.acceptance_criteria_json')='text' ORDER BY seq DESC LIMIT 1`,intake.id,verifier.seq);
    const laterEdit=this.db.one(`SELECT 1 FROM intake_events WHERE task_id=? AND seq>?
      AND kind='intake_updated' AND json_type(body_json,'$.acceptance_criteria_json')='text' LIMIT 1`,intake.id,verifier.seq);
    if(!laterEdit)return true;
    const created=this.db.one<{criteria:string}>(`SELECT json_extract(body_json,'$.acceptance_criteria') AS criteria
      FROM intake_events WHERE task_id=? AND kind='created' LIMIT 1`,intake.id);
    return (criteriaEdit?.criteria??created?.criteria)===intake.acceptance_criteria_json;
  }

  /** Reclassification can release a PASS that the merge gate alone blocked,
   * even when a legacy automatic continuation replaced its completion row. */
  private recoverReadOnlyPass(intake:IntakeRow,at:number):IntakeRow{
    if(!intake.session_id||!['open','failed'].includes(intake.status)
      ||codeTask(this.parse(intake.source_json))||!this.intakeIdle(intake.id))return intake;
    const result=this.db.one<{seq:number;body_json:string}>(`SELECT seq,body_json FROM intake_events WHERE task_id=? AND actor_id=?
      AND kind IN ('task_acceptance_verified','task_acceptance_verification_failed') ORDER BY seq DESC LIMIT 1`,intake.id,VERIFICATION_ACTOR);
    if(!result)return intake;
    const verdict=this.parse(result.body_json) as JsonRecord;
    if(verdict.reason!=='verifier_verdict_pass_merge_gate_blocked'||typeof verdict.session_id!=='string'
      ||typeof verdict.original_session_id!=='string')return intake;
    const classification=this.db.one<{code_task:number}>(`SELECT json_extract(body_json,'$.code_task') AS code_task FROM intake_events
      WHERE task_id=? AND kind='intake_reclassified' AND seq>? ORDER BY seq DESC LIMIT 1`,intake.id,result.seq);
    if(classification?.code_task!==0||!this.verifierCriteriaUnchanged(intake,verdict.session_id))return intake;
    // A manually started replacement supersedes the older verifier. Only the
    // automatic repair chain created by the old gate behavior may be skipped.
    if(this.db.one(`SELECT 1 FROM intake_events WHERE task_id=? AND seq>? AND
      (kind='task_reevaluation_requested' OR kind='session_start_requested' AND actor_id NOT IN (?,?)) LIMIT 1`,
      intake.id,result.seq,COMPLETION_ACTOR,VERIFICATION_ACTOR))return intake;
    const saga=this.db.one<SagaRow>("SELECT * FROM dispatch_sagas WHERE intake_id=? AND session_id=? AND state='complete'",intake.id,verdict.session_id);
    const pass=saga&&this.findVerificationVerdict(intake,saga);
    if(!saga||pass?.verdict!=='pass')return intake;
    const evidence=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
    const completion:CompletionRecord={controlled:true,session_id:intake.session_id,outcome:'claimed',reason:'acceptance_verified',
      summary:pass.summary,depth:this.continuationDepth(intake.id),
      verification:{state:'passed',key:'reclassified:'+saga.operation_id,attempts:Number(verdict.attempt)||0,tries:0,
        next_action_at:null,original_session_id:verdict.original_session_id,previous_verifier_session_id:saga.session_id,excluded_policy_ids:[]},
      delivery:{state:'pending',key:'terminal:reclassified:'+saga.operation_id,tries:0,next_action_at:at}};
    const updated={...intake,status:'accepted',updated_at:at,final_evidence_json:JSON.stringify({...evidence,completion})};
    this.db.run('UPDATE intakes SET status=?,final_evidence_json=?,updated_at=? WHERE id=?',updated.status,updated.final_evidence_json,at,intake.id);
    this.appendEvent(intake.id,'reclassified-pass:'+saga.operation_id,VERIFICATION_ACTOR,'task_acceptance_verified',
      {session_id:saga.session_id,original_session_id:verdict.original_session_id,verdict:'pass',reason:'merge_gate_removed',prior_result_seq:result.seq},at);
    return updated;
  }

  /** Why an `open` intake cannot be re-evaluated yet, or undefined when it is
   * idle and has a last session. An intake reopened by retirement or by an
   * operator note keeps the session that ran the work; one that never ran has
   * nothing to verify. */
  private openReevaluateRefusal(intake:IntakeRow):Response|undefined{
    const live=this.db.one<{session_id:string}>("SELECT session_id FROM dispatch_sagas WHERE intake_id=? AND state<>'complete' LIMIT 1",intake.id);
    if(live)return error('reevaluation_session_active',409,`session ${live.session_id} on this intake is still active; wait for it to finish or stop it (hub sessions stop ${live.session_id})`);
    if(!intake.session_id)return error('reevaluation_not_applicable',409,`intake is open and never ran, so there is no finished session to re-evaluate; start the work with hub sessions start --intake-task-id ${intake.id}, or archive it with hub intake close ${intake.id} --note TEXT`);
    return undefined;
  }

  /** The command that moves an unaccepted intake forward: re-evaluate its
  * finished session, or run the work when no session finished yet. An intake
  * outside failed/open (needs_attention, archived) is reopened first. */
  private acceptanceNextStep(intake:IntakeRow):string{
    const reopen=['failed','open'].includes(intake.status)?'':`reopen it with hub intake update ${intake.id} --status open, then `;
    const finished=!!intake.session_id&&!!this.db.one("SELECT 1 FROM dispatch_sagas WHERE session_id=? AND intake_id=? AND state='complete'",intake.session_id,intake.id);
    return finished
      ?`${reopen}run hub intake reevaluate ${intake.id}: an independent verifier checks the finished session and a pass accepts the intake`
      :`${reopen}run hub sessions start --intake-task-id ${intake.id}: no session has finished on it yet, and Hub verifies the work when one does`;
  }

  /** Operator: re-run Hub's gate on an intake that ended failed, is waiting for
   * review, or sits `open` with no live session (reopened by retirement or by an
   * operator note): an independent verifier checks every criterion and the merge
   * gate; a pass accepts the intake, a fail sends it back with named gaps. */
  private async reevaluate(request:Request,intakeId:string):Promise<Response>{
    const actor=actorFrom(request),body=await bodyObject(request,4096),key=this.idempotencyKey(request,body);
    if(!key||Object.keys(body).some(k=>!['key','reason'].includes(k)))return error('invalid_reevaluation',400);
    if(body.reason!==undefined&&(typeof body.reason!=='string'||body.reason.length>500))return error('invalid_reevaluation',400);
    if(!hasScope(actor,'operator:admin'))return error('forbidden',403);
    const eventKey='reevaluate:'+intakeId+':'+key,round='re'+(await sha256Hex(eventKey)).slice(0,12);
    const result=this.transaction(()=>{
      const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
      if(!intake)return error('intake_not_found',404);
      const previous=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE event_key=?',eventKey);
      if(previous)return json({reevaluation:'requested',duplicate:true,intake_id:intake.id,...(this.parse(previous.body_json) as JsonRecord)});
      const idleOpen=intake.status==='open';
      if(idleOpen){const refusal=this.openReevaluateRefusal(intake);if(refusal)return refusal;}
      const evidence=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
      const pending=(evidence.completion as CompletionRecord|undefined)?.verification;
      if(idleOpen&&pending?.state==='pending')return error('reevaluation_pending',409,'independent verification is already scheduled; check progress with hub intake show '+intakeId);
      if(!idleOpen&&!['failed','completed-awaiting-review'].includes(intake.status)){
        const next=intake.status==='accepted'?'it is already accepted'
          :['queued','running'].includes(intake.status)?'a session is live on it; wait for that session to finish'
          :['needs_attention','archived'].includes(intake.status)?`reopen it with hub intake update ${intake.id} --status open, then run hub intake reevaluate ${intake.id}`
          :'only failed, completed-awaiting-review or idle open intakes are re-evaluated';
        return error('reevaluation_not_applicable',409,`intake is ${intake.status}; ${next}`);
      }
      const saga=intake.session_id?this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',intake.session_id,intake.id):undefined;
      if(!saga||saga.state!=='complete')return error('reevaluation_session_active',409,'the intake has no finished session to re-evaluate');
      const criteria=this.parse(intake.acceptance_criteria_json);
      if(!Array.isArray(criteria)||!criteria.length)return error('acceptance_criteria_required',409);
      const launch=(this.parse(saga.launch_spec_json) as JsonRecord|null)??{};
      const noContract=(kind:string)=>error('reevaluation_not_applicable',409,`the last session (${kind}) carries no completion contract; start a session (hub sessions start --intake-task-id ${intake.id}) so Hub verifies it, or archive it with a note: hub intake update ${intake.id} --status archived --note TEXT`);
      if(String(launch.engine??'').toLowerCase()==='shell')return noContract('operator shell');
      if(launch.start_canary===true)return noContract('start canary');
      // The work under review is the implementation session: when the intake
      // last ran a verifier, re-evaluate that verifier's origin, never the verifier.
      const lastRoute=(this.parse(saga.routing_json) as JsonRecord|null)??{};
      const origin=lastRoute.acceptance_verification===true
        ?this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',String(lastRoute.verification_origin_session_id??''),intake.id):saga;
      if(!origin||origin.state!=='complete')return error('reevaluation_origin_missing',409,'the implementation session of the last verification is unknown');
      for(const row of [saga,origin]){
        const route=(this.parse(row.routing_json) as JsonRecord|null)??{};
        if(route.completion_contract!==true)
          this.db.run('UPDATE dispatch_sagas SET routing_json=? WHERE operation_id=?',JSON.stringify({...route,completion_contract:true}),row.operation_id);
      }
      const now=Date.now();
      const reason=typeof body.reason==='string'&&body.reason.trim()?body.reason.trim():'operator re-evaluation';
      const summary=`Re-evaluation requested (${reason}). Check the current state of the work (merged PRs, deployed code, recorded notes), not only the last session.`;
      const record:CompletionRecord={controlled:true,session_id:saga.session_id,outcome:'unfinished',reason:'reevaluation_requested',depth:0,summary,
        verification:{state:'pending',key:'verify:'+origin.session_id+':'+round+':1',attempts:0,tries:0,next_action_at:now,original_session_id:origin.session_id,
          summary,excluded_policy_ids:[],round}};
      const at=Math.max(now,intake.updated_at+1);
      this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',JSON.stringify({...evidence,completion:record}),at,intake.id);
      const view={session_id:saga.session_id,original_session_id:origin.session_id,round,reason,previous_status:intake.status};
      this.appendEvent(intake.id,eventKey,actor!.id,'task_reevaluation_requested',view,at);
      return json({reevaluation:'requested',intake_id:intake.id,...view},202);
    });
    await this.scheduleNext();
    return result;
  }

  private async rearmContinuation(request:Request,intakeId:string):Promise<Response>{
    const actor=actorFrom(request);
    if(actor?.kind!=='operator'||!hasScope(actor,'operator:admin'))return error('forbidden',403,'Re-arming a continuation requires operator:admin');
    const body=await bodyObject(request,4096),key=this.idempotencyKey(request,body);
    if(!key||Object.keys(body).some(k=>!['key','reason'].includes(k))
      ||(body.reason!==undefined&&(typeof body.reason!=='string'||body.reason.length>500)))return error('invalid_continuation_rearm',400);
    const reason=typeof body.reason==='string'&&body.reason.trim()?body.reason.trim():null;
    const eventKey='continuation-rearm:'+intakeId+':'+key;
    const continuationKey='continue:rearm:'+await sha256Hex(eventKey);
    const result=this.transaction(()=>{
      const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
      if(!intake)return error('intake_not_found',404);
      const previous=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE event_key=?',eventKey);
      if(previous){
        const receipt=this.parse(previous.body_json) as JsonRecord;
        if(receipt.reason!==reason)return error('idempotency_conflict',409);
        return json({rearmed:true,duplicate:true,intake_id:intakeId,...receipt});
      }
      if(intake.status!=='open')return error('continuation_rearm_not_open',409,`intake is ${intake.status}; re-arm requires an open intake`+
        (intake.status==='failed'?`. Reopen it with hub intake update ${intakeId} --status open, then re-arm.`:''));
      if(this.db.one("SELECT 1 FROM dispatch_sagas WHERE intake_id=? AND state!='complete' LIMIT 1",intakeId))
        return error('continuation_rearm_session_active',409,'the intake has a live or pending session');
      const evidence=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
      const record=evidence.completion as CompletionRecord|undefined;
      const saga=intake.session_id?this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',intake.session_id,intakeId):undefined;
      const refused=record?.continuation;
      if(record?.controlled!==true||record.session_id!==intake.session_id||refused?.state!=='refused'||!this.completionControlled(saga))
        return error('continuation_rearm_not_refused',409,'the current completed session has no refused Hub continuation');
      const now=Date.now();
      const at=Math.max(now,intake.updated_at+1);
      record.continuation={state:'pending',key:continuationKey,tries:0,next_action_at:now};
      if(record.delivery?.state==='pending')delete record.delivery;
      this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',JSON.stringify({...evidence,completion:record}),at,intakeId);
      const receipt={session_id:record.session_id,continuation_key:continuationKey,previous_key:refused.key,
        previous_reason:refused.last_reason??null,previous_tries:refused.tries,reason};
      this.appendEvent(intakeId,eventKey,actor.id,'task_continuation_rearmed',receipt,at);
      return json({rearmed:true,intake_id:intakeId,...receipt},202);
    });
    if(result.ok)await this.scheduleNext();
    return result;
  }

  private designGateEvents(intakeId:string):DesignGateEvent[]{
    const found:DesignGateEvent[]=[];
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 200",intakeId)){
      const append=this.parse(row.body_json) as JsonRecord|null;
      if(!append)continue;
      found.push({
        ...(typeof append.note==='string'?{note:append.note}:{}),
        ...(append.evidence&&typeof append.evidence==='object'&&!Array.isArray(append.evidence)?{evidence:append.evidence as JsonRecord}:{}),
      });
    }
    return found;
  }

  /** Every merge observation of the intake, newest first: work may be merged
   * in several repositories, so the gate reads the newest one of each. */
  private mergeEvidenceRecords(intakeId:string):unknown[]{
    const found:unknown[]=[];
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 200",intakeId)){
      const append=this.parse(row.body_json) as JsonRecord|null,evidence=append?.evidence as JsonRecord|undefined;
      if(evidence?.kind==='merge_gate')found.push(evidence);
    }
    return found;
  }

  /** Latest worker-reported end-of-work git/PR state, if the worker recorded one. */
  private latestExitGitState(intakeId:string):ExitGitState|undefined{
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 200",intakeId)){
      const append=this.parse(row.body_json) as JsonRecord|null,evidence=append?.evidence as JsonRecord|undefined;
      if(evidence?.kind==='exit_git_state'&&!exitGitStateShapeError(evidence))return evidence as unknown as ExitGitState;
    }
    return undefined;
  }

  /** Explicit PR close/supersede records, newest first. */
  private prResolutionRecords(intakeId:string):JsonRecord[]{
    const found:JsonRecord[]=[];
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 200",intakeId)){
      const append=this.parse(row.body_json) as JsonRecord|null,evidence=append?.evidence as JsonRecord|undefined;
      if(evidence?.kind==='pr_resolution'&&!prResolutionShapeError(evidence))found.push(evidence);
    }
    return found;
  }

  /** Latest worker completion claim (session_finished/task_complete), for the
   * git-reference flag on merge-state: the record must name its merge. */
  private latestCompletionClaim(intakeId:string):{summary?:string;acceptance?:unknown}|undefined{
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 200",intakeId)){
      const append=this.parse(row.body_json) as JsonRecord|null,evidence=append?.evidence as JsonRecord|undefined;
      if(evidence&&(evidence.kind==='session_finished'||evidence.kind==='task_complete'))
        return {summary:typeof evidence.summary==='string'?evidence.summary:undefined,acceptance:evidence.acceptance};
    }
    return undefined;
  }

  /** An explicit close/supersede with a real reason satisfies the merge gate
   * at acceptance: the verifier already passed every criterion, and the
   * resolution names why no merge was needed (superseding commit/PR or why
   * the work became obsolete). A bare "closed" without a reason never counts. */
  private prResolutionSatisfies(intakeId:string):JsonRecord|undefined{
    for(const rec of this.prResolutionRecords(intakeId)){
      if((rec.resolution==='closed_superseded'||rec.resolution==='closed_obsolete')
        &&typeof rec.reason==='string'&&rec.reason.trim().length>=10)return rec;
      if(rec.resolution==='merged')return rec;
    }
    return undefined;
  }

  /** Whether this intake orders work through a pull request: only then does
   * the completion contract carry the PR-recording paragraph. */
  private prOrderedWork(intake: IntakeRow): boolean {
    if (isNoBranchRepo(intake.project)) return false;
    const parsed = this.parse(intake.acceptance_criteria_json);
    return prOnlyOrdered(intake.title, intake.text, Array.isArray(parsed) ? parsed.filter((c): c is string => typeof c === 'string') : []);
  }

  /** Every `pr_opened` record on the intake (newest record per repo#number). */
  private recordedIntakePrs(intakeId:string):RecordedPr[]{
    const evidences:unknown[]=[];
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq ASC LIMIT 2000",intakeId)){
      const body=this.parse(row.body_json) as JsonRecord|null;
      if(body&&body.evidence!==undefined)evidences.push(body.evidence);
    }
    return recordedPrs(evidences);
  }

  /** Recorded PRs with no merged merge_gate observation. */
  private unmergedRecordedPrs(intakeId:string):RecordedPr[]{
    return unmergedPrs(this.recordedIntakePrs(intakeId),this.mergeEvidenceRecords(intakeId));
  }

  /** Recorded PRs still owed a merge: unmerged and not covered by a
   * satisfying explicit close/supersede (intake d1f280b9 `pr_resolution`
   * with a real reason stands in for the merge). */
  private openRecordedPrs(intakeId:string):RecordedPr[]{
    const open=this.unmergedRecordedPrs(intakeId);
    if(!open.length)return open;
    const resolved=new Set<string>();
    for(const rec of this.prResolutionRecords(intakeId)){
      if(typeof rec.pr_url!=='string')continue;
      if(rec.resolution==='merged')resolved.add(rec.pr_url.toLowerCase().split(/[?#]/)[0]);
      else if((rec.resolution==='closed_superseded'||rec.resolution==='closed_obsolete')
        &&typeof rec.reason==='string'&&rec.reason.trim().length>=10)
        resolved.add(rec.pr_url.toLowerCase().split(/[?#]/)[0]);
    }
    if(!resolved.size)return open;
    return open.filter(pr=>!resolved.has(pr.pr_url.toLowerCase()));
  }

  /** Whether a fix session already started for this PR (bounded to one). */
  private prFixSessionStarted(intakeId:string,pr:RecordedPr):boolean{
    const evidences:unknown[]=[];
    for(const row of this.db.all<{body_json:string}>(`SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append'
      AND json_extract(body_json,'$.evidence.kind')=? ORDER BY seq ASC LIMIT 200`,intakeId,PR_FIX_STARTED_KIND)){
      const body=this.parse(row.body_json) as JsonRecord|null;
      if(body&&body.evidence!==undefined)evidences.push(body.evidence);
    }
    return prFixStarted(evidences,pr.repo,pr.number);
  }

  /** Review-only by design: every non-verifier session ever started on the
   * intake had purpose review/think (an independent review child), so no code
   * or PR can be expected and the merge gate does not apply. */
  private reviewOnlyIntake(intake:IntakeRow):boolean{
    let seen=false;
    for(const row of this.db.all<{launch_spec_json:string;routing_json:string|null}>('SELECT launch_spec_json,routing_json FROM dispatch_sagas WHERE intake_id=? LIMIT 200',intake.id)){
      if((this.parse(row.routing_json??'{}') as JsonRecord|null)?.acceptance_verification===true)continue;
      const purpose=(this.parse(row.launch_spec_json) as JsonRecord|null)?.purpose;
      if(purpose!=='review'&&purpose!=='think')return false;
      seen=true;
    }
    return seen;
  }

  /** True when the independent verifier may waive the merge gate by attesting
   * `no_code_changes: true` (operational/conditional intakes that resolved with
   * zero code changes). Fail-closed: any explicit PR/direct-push order in the
   * brief, any recorded PR, any dirty/PR exit_git_state, any host git_salvage
   * branch, or any merge_gate observation of a PR or of a commit citing this
   * intake keeps the gate mandatory. */
  private noCodeChangesWaivesGate(intake:IntakeRow):boolean{
    let criteria:string[]=[];
    try{const parsed=JSON.parse(intake.acceptance_criteria_json);if(Array.isArray(parsed))criteria=parsed.filter((c:unknown):c is string=>typeof c==='string');}catch{}
    if(prOnlyOrdered(intake.title,intake.text,criteria)||directMainAllowed(intake.title,intake.text,criteria))return false;
    if(this.recordedIntakePrs(intake.id).length>0)return false;
    const gitState=this.latestExitGitState(intake.id);
    if(gitState&&(gitState.pr_url||unmergedProblems(gitState).length>0))return false;
    const hasSalvage=!!this.db.one(`SELECT 1 FROM intake_events WHERE task_id=? AND kind='worker_append'
      AND json_type(body_json,'$.evidence.git_salvage.branch')='text' LIMIT 1`,intake.id);
    if(hasSalvage)return false;
    for(const raw of this.mergeEvidenceRecords(intake.id)){
      const rec=raw as Record<string,unknown>;
      if(typeof rec.pr_url==='string'&&/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*(?:\?.*)?$/.test(rec.pr_url))return false;
      if(isDirectMain(rec)&&commitCitesIntake(rec.commit_message,intake.id))return false;
    }
    return true;
  }

  /** True when the latest acceptance verification passed with a verified
   * `no_code_changes: true` attestation, criteria are unchanged, and no code
   * artifacts exist on the intake. */
  private verifiedNoCodeChanges(intake:IntakeRow):boolean{
    const latest=this.db.one<{kind:string;body_json:string}>(`SELECT kind,body_json FROM intake_events
      WHERE task_id=? AND actor_id=? AND kind IN ('task_acceptance_verified','task_acceptance_verification_failed')
      ORDER BY seq DESC LIMIT 1`,intake.id,VERIFICATION_ACTOR);
    if(!latest||latest.kind!=='task_acceptance_verified')return false;
    const body=this.parse(latest.body_json) as JsonRecord|null;
    if(body?.no_code_changes!==true||typeof body.session_id!=='string')return false;
    return this.verifierCriteriaUnchanged(intake,body.session_id)&&this.noCodeChangesWaivesGate(intake);
  }

  private gateRequired(intake:IntakeRow):boolean{
    return codeTask(this.parse(intake.source_json))&&!this.reviewOnlyIntake(intake)&&!this.verifiedNoCodeChanges(intake);
  }

  private intakeMergeGate(intake:IntakeRow){
    const required=this.gateRequired(intake);
    if(!required)return mergeGateAll(false,[]);
    // Citations: the intake text and worker-written records (notes, DONE records),
    // never merge observations or Hub's own refusal/alert records, which quote the URL.
    // Commit-based reconciliation: a recorded direct commit whose message cites
    // this intake (Hub-Task trailer or bare intake UUID) cites its own SHA, so
    // cross-repo direct work links itself without a separate note.
    const records=this.mergeEvidenceRecords(intake.id);
    let corpus:string|undefined;
    const cited=(url:string)=>{
      // Commit-based reconciliation: a recorded direct commit whose OWN message
      // cites this intake (Hub-Task trailer or bare intake UUID) cites its own
      // SHA, so cross-repo direct work links itself without a separate note.
      // The trailer binds to the exact commit carrying it: a trailer on one
      // recorded commit never satisfies the citation for a different SHA.
      if(/^[0-9a-f]{40,64}$/i.test(url)){
        const needle=url.toLowerCase();
        if(records.some(r=>{
          const rec=r as Record<string,unknown>;
          const shas=[rec.head_sha,rec.merge_commit_sha]
            .filter((s):s is string=>typeof s==='string').map(s=>s.toLowerCase());
          return shas.includes(needle)&&commitCitesIntake(rec.commit_message,intake.id);
        }))return true;
      }
      if(corpus===undefined){
        const parts=[intake.title,intake.text];
        for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' ORDER BY seq DESC LIMIT 2000",intake.id)){
          const body=this.parse(row.body_json) as JsonRecord|null;
          if((body?.evidence as JsonRecord|undefined)?.kind==='merge_gate')continue;
          parts.push(row.body_json);
        }
        corpus=parts.join('\n').toLowerCase();
      }
      // Not a prefix of a longer PR number (pull/1 vs pull/12).
      const needle=url.toLowerCase();
      for(let at=corpus.indexOf(needle);at>=0;at=corpus.indexOf(needle,at+1))
        if(!/[0-9]/.test(corpus.charAt(at+needle.length)))return true;
      return false;
    };
    let criteria:string[]=[];
    try{const parsed=JSON.parse(intake.acceptance_criteria_json);if(Array.isArray(parsed))criteria=parsed.filter((c:unknown):c is string=>typeof c==='string');}catch{}
    // Direct-to-main is the default: allowed unless the intake explicitly
    // requests a PR. An explicit direct-push order or no-branch repo policy always wins.
    const directAllowed=isNoBranchRepo(intake.project)||directMainAllowed(intake.title,intake.text,criteria)||!prOnlyOrdered(intake.title,intake.text,criteria);
    const gate=mergeGateAll(true,records,intake.project,cited,directAllowed);
    // Explicit close/supersede (intake d1f280b9 AC1): the verifier already
    // passed every criterion in the merge_gate_only lane; a recorded reason
    // naming the superseding work (or why it became obsolete) stands in for
    // the merge. Without it the gate stays fail-closed.
    if(!gate.ok){
      const resolution=this.prResolutionSatisfies(intake.id);
      if(resolution)return {required:true,ok:true,evidence:gate.evidence,problems:[] as string[]};
    }
    // A recorded PR is a merge the intake owns: the gate holds until every
    // recorded PR is merged or explicitly resolved, on every acceptance path
    // (claim, verifier, operator done, auto-close).
    const unmerged=this.openRecordedPrs(intake.id);
    if(!unmerged.length)return gate;
    const problems=[...gate.problems,...unmerged.map(pr=>
      `recorded PR ${pr.pr_url} is not merged; the Hub PR steward merges it once its checks are green, or merge it and run hub intake merge-check ${intake.id} --pr ${pr.pr_url}`)];
    return {required:true as const,ok:false as const,problems,...(gate.evidence?{evidence:gate.evidence}:{})};
  }

  /** A close-only edit from the intake's own worker session (G-403): only a
   * status flip plus routing fields, never content, priority, project or
   * reclassification. `accepted` additionally needs verified completion (or
   * the merge_gate_only release) checked at the call site; `archived` is
   * admitted here and restricted to non-code intakes at the call site. */
  private workerCloseEdit(body: JsonRecord): boolean {
    if(body.status!=='accepted'&&body.status!=='archived')return false;
    if(body.archive_reason!==undefined&&body.status!=='archived')return false;
    return Object.keys(body).every(k=>['key','expected_updated_at','status','note','archive_reason'].includes(k));
  }

  /** The independent verifier passed every criterion and only the merge gate
   * held acceptance back: once the gate is satisfied, an operator's `done`
   * (the Developer's live check) accepts without another verifier round. */
  private onlyMergeBlocked(intake:IntakeRow,completion:CompletionRecord|undefined):boolean{
    const v=completion?.verification;
    if(!v||v.state!=='failed')return false;
    if(v.merge_gate_only===true)return true;
    // Records written before merge_gate_only existed: Hub's own verification
    // event says the merge gate blocked, and every gap is a Hub merge-gate gap
    // (either the current suffix or the pre-Dec-2026 PR-era suffix).
    const event=this.db.one<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='task_acceptance_verification_failed' ORDER BY seq DESC LIMIT 1",intake.id);
    const body=event?this.parse(event.body_json) as JsonRecord|null:null;
    return body?.merge_gate_blocked===true&&Array.isArray(v.gaps)&&v.gaps.length>0
      &&v.gaps.every(gap=>typeof gap==='string'&&gap.startsWith('Merge gate: ')&&(gap.endsWith('Run hub intake merge-check after updating the PR and CI.')||gap.endsWith('Run hub intake merge-check after pushing and green CI.')));
  }

  private async editIntake(request:Request,intakeId:string):Promise<Response>{
    const actor=actorFrom(request),body=await bodyObject(request,65_536),key=this.idempotencyKey(request,body);normalizeCriteria(body);
    if(body.priority!==undefined){const priority=parseIntakePriority(body.priority);if(priority===null)return error('invalid_intake_edit',400);body.priority=priority;}
    if(!key)return error('idempotency_key_required',400);
    const editable=['title','text','acceptance_criteria','status','priority','note','project','code_task','ui','paths','changed_files','parent_intake_id','model_constraints','operator_step',...INTAKE_CONTEXT_FIELDS],allowed=['key','expected_updated_at','force','archive_reason',...editable];
    if(!editable.some(k=>body[k]!==undefined)||Object.keys(body).some(k=>!allowed.includes(k)))return error('unknown_intake_field',400);
    if(body.code_task!==undefined&&typeof body.code_task!=='boolean')return error('invalid_code_task',400);
    if(body.ui!==undefined&&typeof body.ui!=='boolean')return error('invalid_ui_flag',400);
    if(body.force!==undefined&&typeof body.force!=='boolean')return error('invalid_intake_edit',400);
    if(body.archive_reason!==undefined&&!['cancelled','superseded'].includes(String(body.archive_reason)))return error('invalid_intake_edit',400);
    const pathsNorm=normalizePathList(body.paths,'paths');
    if(pathsNorm.error)return error('invalid_paths',400,pathsNorm.error);
    const changedNorm=normalizePathList(body.changed_files,'changed_files');
    if(changedNorm.error)return error('invalid_changed_files',400,changedNorm.error);
    if(body.model_constraints!==undefined){
      if(!hasScope(actor,'operator:admin'))return error('forbidden',403,'only an operator can set model constraints');
      body.model_constraints=normalizeModelConstraint(body.model_constraints);
    }
    if(body.parent_intake_id!==undefined&&body.parent_intake_id!==null&&(typeof body.parent_intake_id!=='string'||!body.parent_intake_id.trim()))return error('invalid_parent_intake_id',400);
    if(typeof body.parent_intake_id==='string'&&body.parent_intake_id.trim().length<6)return error('prefix_too_short',400,'parent_intake_id prefix must be at least 6 characters');
    if(body.project!==undefined&&(typeof body.project!=='string'||!/^[A-Za-z0-9._-]{1,100}\/[A-Za-z0-9._-]{1,100}$/.test(body.project)))return error('invalid_intake_project',400);
    if(body.title!==undefined&&(typeof body.title!=='string'||!body.title.trim()||body.title.length>240)||body.text!==undefined&&(typeof body.text!=='string'||!body.text.trim()||new TextEncoder().encode(body.text).length>32_768)||body.note!==undefined&&(typeof body.note!=='string'||!body.note.trim()||body.note.length>4000)||body.priority!==undefined&&(!Number.isInteger(body.priority)||Number(body.priority)<0||Number(body.priority)>3))return error('invalid_intake_edit',400);
    // Hub sets failed and completed-awaiting-review itself, from a session's
    // end: name the commands that move the intake instead of a bare code.
    if(body.status!==undefined&&!['open','archived','needs_attention','accepted'].includes(String(body.status)))
      return error('invalid_intake_edit',400,`status ${String(body.status).slice(0,40)} is not settable; use open, archived, needs_attention or accepted. Verify finished work: hub intake reevaluate ${intakeId}; continue it: hub sessions start --intake-task-id ${intakeId}`);
    if(INTAKE_CONTEXT_FIELDS.some(field=>body[field]!==undefined&&body[field]!==null&&(typeof body[field]!=='string'||new TextEncoder().encode(body[field] as string).length>8192)))return error('invalid_intake_context',400);
    if(body.acceptance_criteria!==undefined){const problem=criteriaError(body.acceptance_criteria);if(problem)return problem;}
    if(body.operator_step!==undefined&&body.operator_step!==null){
      const parsed=validateOperatorStepInput(body.operator_step);
      if(parsed.error||!parsed.step)return error('invalid_operator_step',400,parsed.error);
      body.operator_step={kind:parsed.step.kind,command:parsed.step.command,target:parsed.step.target};
    }
    const digest=await sha256Hex(JSON.stringify(body)),scope='intake:edit:'+intakeId;
    const replay=this.idempotent(scope,key,digest);if(replay instanceof Response)return replay;
    const result=this.transaction(()=>{
      const row=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);if(!row)return error('intake_not_found',404);
      // Workers carry intake:append, never intake:write, so a blanket edit
      // check 403s every worker close (G-403). The intake's own worker session
      // may still close its own intake once its session has ended: accept with
      // verified completion, or archive a non-code intake with a note. Nothing
      // else is editable, and an active session is never closed this way (the
      // intake_active fence below still applies).
      const ownWorker=!!actor&&actor.kind==='agent'&&actor.id==='session:'+row.session_id&&hasScope(actor,'intake:append');
      const activeSaga=!!row.session_id&&!!this.db.one<SagaRow>("SELECT operation_id FROM dispatch_sagas WHERE session_id=? AND state<>'complete'",row.session_id);
      let workerClose=false;
      if(ownWorker&&!activeSaga&&this.workerCloseEdit(body)){
        if(body.status==='accepted')workerClose=true;
        else if(!this.intakeMergeGate(row).required)workerClose=true;
      }
      if(!this.canProject(actor,row.project,'intake:write')&&!workerClose)return error('forbidden',403);
      if(replay)return json({intake:this.viewIntake(row),duplicate:true});
      if(body.project!==undefined&&body.project!==row.project&&!this.canProject(actor,body.project as string,'intake:write'))return error('forbidden',403);
      if(body.expected_updated_at!==undefined&&body.expected_updated_at!==row.updated_at)return error('intake_version_conflict',409);
      if(body.code_task!==undefined&&!hasScope(actor,'operator:admin'))return error('forbidden',403,'only an operator can reclassify an intake');
      if(body.parent_intake_id!==undefined&&!hasScope(actor,'operator:admin'))return forbiddenScope('operator:admin','only an operator can set parent_intake_id');
      let nextParentId=row.parent_intake_id;
      if(body.parent_intake_id!==undefined){
        const resolved=this.resolveParentIntakeId(row.id,body.parent_intake_id as string|null);
        if(resolved instanceof Response)return resolved;
        nextParentId=resolved;
      }
      // An `open` intake with no live dispatch was reopened (retirement, an
      // operator note) after its session ended: it is released like a failed one
      // when the verifier had passed every criterion and only the gate held it.
      const idleOpen=row.status==='open'&&this.intakeIdle(row.id);
      const mergeGateReleased=(completion: CompletionRecord|undefined)=>(hasScope(actor,'operator:admin')||workerClose)
        &&this.onlyMergeBlocked(row,completion)
        &&(row.status==='failed'||idleOpen&&this.currentReopenedVerdict(row,completion));
      if(body.status==='accepted'){
        const gate=this.intakeMergeGate(row);
        if(!gate.ok){
          const at=Date.now(),alert={recipient:DEVELOPER_ALERT_RECIPIENT,kind:'merge_gate_blocked',session_id:row.session_id,
            problems:gate.problems,head_sha:gate.evidence?.head_sha??null,pr_url:gate.evidence?.pr_url??null};
          this.appendEvent(row.id,'merge-gate-blocked:'+row.id+':'+key,COMPLETION_ACTOR,'developer_alert_raised',alert,at);
          this.appendEvent(row.id,'merge-gate-owner:'+row.id+':'+key,COMPLETION_ACTOR,'intake_context_updated',{
            ...this.intakeContext(row.id),owner:DEVELOPER_ALERT_RECIPIENT,
            current_state:'Hub refused to accept code work because the programmatic GitHub merge gate is not satisfied.',
            next_step:'Developer: inspect the merge-gate problems, push the work straight to origin/main (fast-forward, no PR) with green checks on the exact SHA, then run hub intake merge-check.'},at);
          console.error('[hub2] MERGE_GATE_BLOCKED alert='+DEVELOPER_ALERT_RECIPIENT,JSON.stringify({intake_id:row.id,...alert}));
          return error('merge_gate',409,JSON.stringify({problems:gate.problems,pr_url:gate.evidence?.pr_url??null,head_sha:gate.evidence?.head_sha??null}));
        }
        const final=this.parse(row.final_evidence_json??'{}') as JsonRecord;
        const completion=final.completion as CompletionRecord|undefined;
        const verifiedPass=completion?.controlled===true&&completion.verification?.state==='passed';
        const mergeReleased=mergeGateReleased(completion);
        if(completion?.controlled===true&&!verifiedPass&&!mergeReleased)
          return error('acceptance_verification_required',409,`Independent acceptance verification must pass before this intake can be accepted; run hub intake reevaluate ${intakeId} to start it (a pass accepts the intake).`);
      }
      const changesCore=body.title!==undefined||body.text!==undefined||body.acceptance_criteria!==undefined||body.status!==undefined;
      if(changesCore&&(['queued','running'].includes(row.status)||(row.session_id&&this.db.one<SagaRow>("SELECT * FROM dispatch_sagas WHERE session_id=? AND state<>'complete'",row.session_id))))return error('intake_active',409,'intake is active; use POST /api/intakes/:id/amend (`hub intake amend`) to append acceptance criteria or notes without stopping the session');
      if(body.status==='accepted'){
        const finalAccept=this.parse(row.final_evidence_json??'{}') as JsonRecord;
        const acceptCompletion=finalAccept.completion as CompletionRecord|undefined;
        const acceptVerified=acceptCompletion?.controlled===true&&acceptCompletion.verification?.state==='passed';
        const acceptReleased=mergeGateReleased(acceptCompletion);
        // A reopened intake keeps its passed verification: an idle `open` intake
        // whose verifier already passed is accepted again without another round.
        const stateOk=['completed-awaiting-review','accepted'].includes(row.status)||acceptReleased
          ||idleOpen&&acceptVerified&&this.currentReopenedVerdict(row,acceptCompletion);
        const actorOk=hasScope(actor,'operator:admin')||(workerClose&&(acceptVerified||acceptReleased));
        if(!stateOk||!actorOk)return error('review_required',409,stateOk
          ?'only an operator can accept this intake; its own worker session can accept it only with a verified completion'
          :this.acceptanceNextStep(row));
      }
      if(body.status==='archived'&&row.session_id!==null&&row.status!=='completed-awaiting-review'&&typeof body.note!=='string')return error('review_required',409,`an intake that ran a session is archived with a note: hub intake update ${intakeId} --status archived --note TEXT`);
      const sourceObj={...((this.parse(row.source_json) as JsonRecord|null)??{})};
      const existingCriteria=this.parse(row.acceptance_criteria_json);
      const baseCriteria:string[]=Array.isArray(body.acceptance_criteria)
        ?(body.acceptance_criteria as string[]).map(v=>v.trim())
        :(Array.isArray(existingCriteria)?existingCriteria.filter((c:unknown):c is string=>typeof c==='string'):[]);
      const designEvents=this.designGateEvents(row.id);
      const uiExplicit=typeof body.ui==='boolean'?body.ui:(typeof sourceObj.ui_explicit==='boolean'?sourceObj.ui_explicit:undefined);
      const uiCheck=detectUiTask({
        project:typeof body.project==='string'?body.project:row.project,
        title:typeof body.title==='string'?body.title.trim():row.title,
        text:typeof body.text==='string'?body.text:row.text,
        acceptance_criteria:baseCriteria,
        ui:uiExplicit,
        code_task:typeof body.code_task==='boolean'?body.code_task:codeTask(sourceObj),
        paths:pathsNorm.paths,
        changed_files:[...(changedNorm.paths??[]),...extractChangedFilesFromEvents(designEvents)],
      });
      const ensuredDesign=ensureDesignAc(baseCriteria,uiCheck.ui,ACCEPTANCE_CRITERIA_MAX_COUNT);
      const isClosing=body.status==='accepted'||(body.status==='archived'&&body.archive_reason!=='cancelled'&&body.archive_reason!=='superseded');
      if(isClosing&&uiCheck.ui){
        if(ensuredDesign.added){
          const autoAt=Date.now();
          sourceObj.ui_task=true;
          if(uiCheck.reasons.length)sourceObj.ui_reasons=uiCheck.reasons;
          this.db.run('UPDATE intakes SET acceptance_criteria_json=?,source_json=?,updated_at=? WHERE id=?',JSON.stringify(ensuredDesign.criteria),JSON.stringify(sourceObj),autoAt,row.id);
          this.appendEvent(row.id,'design-ac-auto:'+row.id+':'+key,COMPLETION_ACTOR,'design_ac_auto_added',{reasons:uiCheck.reasons,acceptance_criteria:ensuredDesign.criteria},autoAt);
        }
        const designGate=evaluateDesignGate({
          ui:true,
          artifacts:this.relations.artifacts(row.id) as Array<{name?:string;media_type?:string}>,
          events:designEvents,
          closeNote:typeof body.note==='string'?body.note:undefined,
        });
        const forceOverride=body.force===true&&hasScope(actor,'operator:admin')&&typeof body.note==='string'&&body.note.trim().length>0;
        if(!designGate.ok&&!forceOverride){
          return error('design_review_required',409,JSON.stringify({problems:designGate.problems,reasons:uiCheck.reasons,design_ac_added:ensuredDesign.added}));
        }
      }
      const nextCriteriaJson=body.acceptance_criteria||ensuredDesign.added?JSON.stringify(ensuredDesign.criteria):row.acceptance_criteria_json;
      const at=Date.now(),next={project:typeof body.project==='string'?body.project:row.project,title:typeof body.title==='string'?body.title.trim():row.title,text:body.text??row.text,acceptance_criteria_json:nextCriteriaJson,status:body.status??row.status,priority:body.priority??row.priority??2,parent_intake_id:nextParentId};
      this.db.run('UPDATE intakes SET original_title=COALESCE(original_title,title),original_text=COALESCE(original_text,text),project=?,title=?,text=?,acceptance_criteria_json=?,status=?,priority=?,parent_intake_id=?,updated_at=? WHERE id=?',next.project,next.title,next.text,next.acceptance_criteria_json,next.status,next.priority,next.parent_intake_id,at,row.id);
      if(INTAKE_CONTEXT_FIELDS.some(field=>body[field]!==undefined)){
        const context={...this.intakeContext(row.id)};
        for(const field of INTAKE_CONTEXT_FIELDS)if(body[field]!==undefined)context[field]=body[field];
        this.appendEvent(row.id,'context:'+row.id+':'+key,actor!.id,'intake_context_updated',context,at);
      }
      if(typeof body.code_task==='boolean'||typeof body.ui==='boolean'||uiCheck.ui!==Boolean(sourceObj.ui_task)||body.model_constraints!==undefined||body.operator_step!==undefined){
        const source={...sourceObj},was=codeTask(source);
        if(typeof body.code_task==='boolean')source.code_task=body.code_task;
        if(typeof body.ui==='boolean')source.ui_explicit=body.ui;
        if(uiCheck.ui||typeof body.ui==='boolean'||uiCheck.ui!==Boolean(sourceObj.ui_task))source.ui_task=uiCheck.ui;
        if(uiCheck.reasons.length)source.ui_reasons=uiCheck.reasons;
        else delete source.ui_reasons;
        if(body.model_constraints!==undefined){
          if(body.model_constraints===null)delete source.model_constraints;
          else source.model_constraints=body.model_constraints;
        }
        if(body.operator_step!==undefined){
          if(body.operator_step===null)delete source.operator_step;
          else source.operator_step={...(body.operator_step as Record<string,unknown>),state:'queued',queued_at:at};
        }
        row.source_json=JSON.stringify(source);
        this.db.run('UPDATE intakes SET source_json=? WHERE id=?',row.source_json,row.id);
        if(typeof body.code_task==='boolean')this.appendEvent(row.id,'code-task:'+row.id+':'+key,actor!.id,'intake_reclassified',{code_task:body.code_task,was,...(body.note?{note:body.note}:{})},at);
        if(body.model_constraints!==undefined)this.appendEvent(row.id,'model-constraints:'+row.id+':'+key,actor!.id,'intake_model_constraints_updated',{model_constraints:body.model_constraints},at);
        if(body.operator_step!==undefined)this.appendEvent(row.id,'operator-step-set:'+row.id+':'+key,actor!.id,'operator_step_set',{operator_step:source.operator_step??null},at);
      }
      this.appendEvent(row.id,'edit:'+row.id+':'+key,actor!.id,'intake_updated',{...next,...(body.note?{note:body.note}:{})},at);
      this.db.run('INSERT INTO idempotency(scope,request_key,request_digest,response_json,created_at,expires_at) VALUES(?,?,?,?,?,?)',scope,key,digest,JSON.stringify({id:row.id}),at,at+180*86400000);
      const updated={...row,...next,updated_at:at} as IntakeRow;
      return json({intake:this.viewIntake(body.code_task===false?this.recoverReadOnlyPass(updated,at):updated)});
    });
    if(result.status<300&&body.parent_intake_id!==undefined){
      const updated=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
      if(updated)await this.registerIntakeRoute(updated);
    }
    if(result.status<300&&typeof body.status==='string'&&['accepted','archived'].includes(body.status))await this.resolveIntakeAttention(intakeId,'intake_closed');
    if(result.ok&&body.code_task===false){
      await this.scheduleNext();
      if(this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId)?.status==='accepted')
        await this.resolveIntakeAttention(intakeId,'intake_closed');
    }
    return result;
  }

  private async startIntake(request: Request, intakeId: string, recoveryLaunch?: JsonRecord, assignment?: IntakeAssignment): Promise<Response> {
    const accepted=await this.serializeRouting(()=>this.prepareStartIntake(request,intakeId,recoveryLaunch,assignment));
    if(accepted instanceof Response)return accepted;
    // Routing decisions are serialized only until their durable receipt exists;
    // dispatch and host launch do not hold the picker queue.
    await this.scheduleNext();
    await this.dispatchSaga(accepted);
    await this.scheduleNext();
    const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',accepted);
    return saga?this.startResponse(saga,['offered','claimed','running'].includes(saga.state)?201:202):error('dispatch_state_unavailable',503);
  }

  /** `remote` holds ancestors prefetched from other projects (remoteModelAncestors); local rows always win. */
  private modelConstraintSnapshot(intakeId:string,remote?:ReadonlyMap<string,ConstraintAncestor>):InheritedModelConstraint[]{
    return inheritedModelConstraints(intakeId,id=>this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',id)??remote?.get(id));
  }

  /** A parent intake may live in another project (cross-project worker children); read it from its owner project. */
  private async remoteModelAncestors(intakeId:string):Promise<Map<string,ConstraintAncestor>>{
    return remoteAncestors(intakeId,id=>this.db.one<IntakeRow>('SELECT id,parent_intake_id,source_json FROM intakes WHERE id=?',id),async id=>{
      const resolved=await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch(new Request('https://control.internal/api/routes/intake/'+encodeURIComponent(id),
        {headers:{'x-hub2-actor':JSON.stringify({id:'service:model-constraints',kind:'operator',scopes:['routing:read']})}}));
      if(resolved.status===404)return undefined;
      if(!resolved.ok)throw new HttpError('intake_model_constraints_ancestor_unavailable',503);
      const {route}=await resolved.json() as {route?:{id?:string;owner?:string}};
      if(route?.id!==id||typeof route.owner!=='string'||!route.owner)return undefined;
      const response=await this.env.PROJECTS.get(this.env.PROJECTS.idFromName(route.owner))
        .fetch(new Request('https://project.hub2.internal/_internal/model-constraint-ancestor/'+encodeURIComponent(id)));
      if(response.status===404)return undefined;
      if(!response.ok)throw new HttpError('intake_model_constraints_ancestor_unavailable',503);
      const row=await response.json() as ConstraintAncestor;
      return row&&row.id===id?{id:row.id,parent_intake_id:row.parent_intake_id??null,source_json:row.source_json??null}:undefined;
    });
  }

  private async serializeRouting<T>(action:()=>Promise<T>):Promise<T>{
    const previous=this.routingQueue;
    let release!:()=>void;
    this.routingQueue=new Promise<void>(resolve=>{release=resolve;});
    await previous;
    try{return await action();}finally{release();}
  }

  private async prepareStartIntake(request: Request, intakeId: string, recoveryLaunch?: JsonRecord, assignment?: IntakeAssignment): Promise<Response|string> {
    const actor = actorFrom(request);
    const body = await bodyObject(request, 65_536);
    if(body.model_constraints!==undefined)return error('model_constraints_start_forbidden',403,'model constraints belong to operator-owned intake metadata');
    const key = this.idempotencyKey(request, body);
    if (!key) return error('idempotency_key_required', 400);
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', intakeId);
    if (!intake) return error('intake_not_found', 404);
    if (assignment && !this.canProject(actor, intake.project, 'intake:write')) return forbiddenScope('intake:write');
    if (!this.canStartIntake(actor, intake)
      && !(typeof body.engine === 'string' && body.engine.toLowerCase() === 'shell' && body.interactive === true
        && actor?.kind === 'operator' && this.canProject(actor, intake.project, 'shell:start'))) {
      if (actor?.kind === 'agent' && actor.id.startsWith('session:') && actor.resource_id === intake.id) {
        return forbiddenScope('operator:admin', 'a worker session cannot start a new session on its own intake; create a child intake first or use operator:admin');
      }
      return forbiddenScope('session:start', `grant session:start with project:${intake.project} or operator:admin`);
    }
    const verificationOf=actor?.id===VERIFICATION_ACTOR&&typeof body.verification_of_session_id==='string'?body.verification_of_session_id:undefined;
    const verificationOrigin=actor?.id===VERIFICATION_ACTOR&&typeof body.verification_origin_session_id==='string'?body.verification_origin_session_id:undefined;
    const verificationAttempt=body.verification_attempt;
    const verificationRound=actor?.id===VERIFICATION_ACTOR&&typeof body.verification_round==='string'&&/^re[0-9a-f]{12}$/.test(body.verification_round)?body.verification_round:undefined;
    if((body.verification_of_session_id!==undefined||body.verification_origin_session_id!==undefined||body.verification_attempt!==undefined||body.verification_round!==undefined)
      &&actor?.id!==VERIFICATION_ACTOR)return error('verification_start_forbidden',403);
    if(body.verification_round!==undefined&&verificationRound===undefined)return error('verification_start_stale',409);
    let verificationPrevious:SagaRow|undefined,verificationOriginal:SagaRow|undefined;
    let reevaluationStart=false,endReview=false;
    const retryStart=actor?.id===RETRY_ACTOR;
    // A Hub continuation excludes the route whose engine failed its preflight check.
    const fallbackStart=retryStart||actor?.id===COMPLETION_ACTOR;
    let excludedPolicyIds:string[]=[];
    const rawExclude=body.exclude_policy_ids;
    if(rawExclude!==undefined){
      if(actor?.id!==VERIFICATION_ACTOR&&!fallbackStart)return error('exclude_policy_forbidden',403,'only Hub verifier, retry and continuation starts may exclude routing policies');
      if(!Array.isArray(rawExclude)||rawExclude.length>16||rawExclude.some(v=>typeof v!=='string'||!v.trim()||v.length>128))return error('invalid_policy_exclusions',400);
      excludedPolicyIds=[...new Set(rawExclude as string[])];
    }
    let excludedMachineIds:string[]|undefined;
    if(body.exclude_machine_ids!==undefined){
      if(!fallbackStart)return error('exclude_machine_forbidden',403,'only Hub retry and continuation starts may exclude machines');
      const raw=body.exclude_machine_ids;
      if(!Array.isArray(raw)||raw.length>8||raw.some(v=>typeof v!=='string'||!/^[A-Za-z0-9_.-]{1,80}$/.test(v)))return error('invalid_machine_exclusions',400);
      excludedMachineIds=[...new Set(raw as string[])];
    }
    if(verificationOf!==undefined){
      if(intake.session_id!==verificationOf||typeof verificationOrigin!=='string'||!Number.isSafeInteger(verificationAttempt)
        ||Number(verificationAttempt)<1||Number(verificationAttempt)>MAX_VERIFICATION_ATTEMPTS)return error('verification_start_stale',409);
      verificationPrevious=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',verificationOf,intake.id);
      verificationOriginal=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',verificationOrigin,intake.id);
      const previousRoute=(this.parse(verificationPrevious?.routing_json??'{}') as JsonRecord|null)??{};
      // The first verifier of an operator re-evaluation checks the intake's last
      // finished session itself, whatever that session claimed.
      const pending=((this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)?.completion as CompletionRecord|undefined)?.verification;
      endReview=verificationRound===undefined&&verificationAttempt===1&&verificationOf===verificationOrigin
        &&previousRoute.acceptance_verification!==true&&pending?.state==='pending'&&pending.attempts===0
        &&pending.original_session_id===verificationOrigin&&pending.key==='verify:'+verificationOriginal?.operation_id;
      reevaluationStart=verificationRound!==undefined&&verificationAttempt===1&&verificationOf===intake.session_id
        &&pending?.state==='pending'&&pending.round===verificationRound&&pending.original_session_id===verificationOrigin;
      if(verificationRound!==undefined&&!reevaluationStart&&previousRoute.verification_round!==verificationRound)return error('verification_start_stale',409);
      // An idle `open` intake admits only the first verifier of an operator
      // re-evaluation round; its status then follows that session.
      if(!verificationPrevious||!verificationOriginal||!this.completionControlled(verificationOriginal)
        ||!(reevaluationStart&&intake.status==='open')&&!['completed-awaiting-review','failed'].includes(intake.status)
        ||(intake.status==='completed-awaiting-review'&&verificationAttempt!==1)
        ||(intake.status==='failed'&&!reevaluationStart&&!endReview&&(previousRoute.acceptance_verification!==true||Number(verificationAttempt)!==Number(previousRoute.verification_attempt)+1
          ||previousRoute.verification_origin_session_id!==verificationOrigin)))return error('verification_start_stale',409);
      if(intake.status==='completed-awaiting-review'&&!reevaluationStart&&(!this.findCompletionClaim(intake,verificationOriginal)
        ||verificationOf!==verificationOrigin))return error('verification_start_stale',409);
      const originalRoute=(this.parse(verificationOriginal.routing_json??'{}') as JsonRecord|null)??{};
      const originalPicker=(originalRoute.picker as JsonRecord|undefined)??{};
      if(typeof originalPicker.policy_id==='string'&&!excludedPolicyIds.includes(originalPicker.policy_id))return error('verification_model_not_independent',409);
      if(Number(verificationAttempt)>1&&typeof previousRoute.picker==='object'&&previousRoute.picker
        &&typeof (previousRoute.picker as JsonRecord).policy_id==='string'
        &&!excludedPolicyIds.includes(String((previousRoute.picker as JsonRecord).policy_id)))return error('verification_model_not_independent',409);
    }
    if ((intake.route_registered !== 1 || !!intake.parent_intake_id) && !await this.registerIntakeRoute(intake)) {
      await this.scheduleNext();
      return error('route_registration_pending', 503);
    }
    const criteria = this.parse(intake.acceptance_criteria_json);
    if (!Array.isArray(criteria) || criteria.length === 0) return error('acceptance_criteria_required', 409);
    const rawWorkspace = body.workspace;
    const machineInput = body.machine_id;
    const engineInput = body.engine;
    const modelInput = body.model;
    const effortInput = body.effort;
    const purpose = sessionPurpose(body.purpose);
    if (body.memory_mb !== undefined && !validSessionMemoryMb(body.memory_mb)) return error('invalid_session_memory', 400);
    const memoryMb = body.memory_mb ?? defaultSessionMemoryMb(intake.project, purpose);
    const intakeWorktreeInput = body.intake_worktree === undefined ? undefined : body.intake_worktree;
    if (intakeWorktreeInput !== undefined && intakeWorktreeInput !== 'detached' && intakeWorktreeInput !== 'successor')
      return error('invalid_intake_worktree', 400);
    if (body.exact_cwd !== undefined && typeof body.exact_cwd !== 'boolean') return error('invalid_exact_cwd', 400);
    const exactCwd = body.exact_cwd === true;
    if(verificationOf!==undefined&&purpose!=='review')return error('verification_purpose_required',400);
    const reasonInput = body.override_reason === undefined ? body.reason : body.override_reason;
    const prompt = typeof body.prompt === 'string' ? body.prompt : intake.text;
    if(body.verification_summary!==undefined&&(actor?.id!==VERIFICATION_ACTOR||typeof body.verification_summary!=='string'||body.verification_summary.length>1200))
      return error('invalid_verification_summary',400);
    const interactive = body.interactive === undefined ? false : body.interactive;
    // Fable hub review P1 (intake 10d768d9): default deadline by purpose —
    // implement/fix/orchestrate 3 h, review 1 h, think (probe) 10 min. An
    // explicit timeout_seconds still wins and is still validated against the
    // start limit. Urgent/high-priority intakes always default to the full
    // budget: a working urgent session must survive past a short default
    // instead of timing out mid-fix.
    const timeoutSeconds = body.timeout_seconds === undefined
      ? (isUrgentPriority(intake.priority) ? MAX_START_TIMEOUT_SECONDS : defaultTimeoutSeconds(purpose)) : body.timeout_seconds;
    const absoluteWorkspace = typeof rawWorkspace === 'string' && (rawWorkspace.startsWith('/') || rawWorkspace.startsWith('\\\\') || /^[A-Za-z]:[\\/]/.test(rawWorkspace));
    const workspaceLabel = typeof rawWorkspace === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(rawWorkspace);
    if (typeof rawWorkspace !== 'string' || rawWorkspace.length > 1024
      || (!absoluteWorkspace && !workspaceLabel) || rawWorkspace.includes('\0')) return error('invalid_workspace', 400);
    // Intake c9182de2: when starting an implement/fix session without --cwd
    // (exact_cwd=false), a caller running inside a Hub worktree (e.g. a parent
    // worker passing `--workspace "$PWD"`) names `<checkout>/.local/hub-worktrees/<id>`.
    // Unwrap to the parent checkout so each intake prepares its own worktree
    // instead of failing on the host with `implement_worktree_owner_conflict`.
    // Same-intake continuations still reuse their own worktree offline via the
    // derived digest under the parent checkout.
    const workspace = (!exactCwd && absoluteWorkspace && (purpose === 'implement' || purpose === 'fix'))
      ? unwrapHubWorktreePath(rawWorkspace) : rawWorkspace;
    const noBranchRepo = body.no_branches === true || isNoBranchRepo(intake.project);
    const intakeWorktree = intake.project === 'hub/scratch' || workspace.toLowerCase() === 'scratch'
      ? undefined : (noBranchRepo ? 'detached' : intakeWorktreeInput);
    // Clone source for a repo-only start: only the exact registry origin of the
    // qualified workspace token, so a host never clones anything else for it.
    const cloneUrl = body.repository_clone_url;
    if (cloneUrl !== undefined && (repositoryCloneUrl(cloneUrl) === undefined
      || await qualifiedRepositoryWorkspace(cloneUrl) !== workspace)) return error('invalid_repository_clone_url', 400);
    if (machineInput !== undefined && (typeof machineInput !== 'string' || !/^[A-Za-z0-9_.-]{1,80}$/.test(machineInput))) return error('invalid_machine_id', 400);
    if (engineInput !== undefined && (typeof engineInput !== 'string' || !/^[A-Za-z0-9_.-]{1,48}$/.test(engineInput))) return error('invalid_engine', 400);
    if (modelInput !== undefined && (typeof modelInput !== 'string' || modelInput.length < 1 || modelInput.length > 128)) return error('invalid_model', 400);
    if (effortInput !== undefined && (typeof effortInput !== 'string' || !/^[A-Za-z0-9_.-]{1,48}$/.test(effortInput))) return error('invalid_effort', 400);
    if (reasonInput !== undefined && (typeof reasonInput !== 'string' || reasonInput.length > 500)) return error('invalid_override_reason', 400);
    if (typeof prompt !== 'string' || prompt.trim().length < 1 || new TextEncoder().encode(prompt).byteLength > 32_768) return error('invalid_prompt', 400);
    if (typeof interactive !== 'boolean') return error('invalid_interactive', 400);
    if (!Number.isInteger(timeoutSeconds) || Number(timeoutSeconds) < 60 || Number(timeoutSeconds) > MAX_START_TIMEOUT_SECONDS) return error('invalid_timeout', 400);
    const continuationOf = actor?.id === COMPLETION_ACTOR && typeof body.continuation_of === 'string' ? body.continuation_of : undefined;
    const withGoal = body.with_goal === undefined ? false : body.with_goal;
    if (typeof withGoal !== 'boolean') return error('invalid_with_goal', 400);
    const managedLabel=body.managed_credential_label;
    const workshopFallback = body.workshop_preparation_fallback === true;
    if (workshopFallback && (actor?.kind !== 'agent' || !/^webhook:[0-9a-f-]{36}$/.test(actor.id)
      || purpose !== 'implement' || interactive || withGoal || engineInput !== 'claude' || modelInput !== 'opus'
      || effortInput !== 'high' || typeof machineInput !== 'string' || managedLabel !== undefined))
      return error('workshop_preparation_fallback_forbidden', 403);
    if(managedLabel!==undefined){
      if(!hasScope(actor,'operator:admin'))return error('forbidden',403);
      if(managedLabel!=='hub-claude'||engineInput!=='claude'||modelInput!=='opus'||effortInput!=='medium'
        ||interactive||withGoal)return error('invalid_managed_credential_route',400);
    }
    if (withGoal&&typeof engineInput==='string'&&engineInput.toLowerCase()==='shell') return error('goal_unavailable', 409);
    const capabilities = body.required_capabilities === undefined ? [] : body.required_capabilities;
    if (!Array.isArray(capabilities) || capabilities.length > 32
      || capabilities.some(value => typeof value !== 'string' || value.length < 1 || value.length > 80)) return error('invalid_required_capabilities', 400);
    // Freelance marketplace applies need the desktop Chrome main profile /
    // Agent Browser Bridge. Pin them to capable hosts even when the caller
    // did not pass --needs: inject the desktop-browser capabilities from the
    // intake title/text so placement cannot fall back to Hetzner.
    const freelanceBrowserCaps = isDesktopBrowserIntake(intake.title, intake.text, capabilities)
      ? [...DESKTOP_BROWSER_CAPABILITIES] : [];
    const requestedCapabilities = [...new Set([...(capabilities as string[]),
      ...freelanceBrowserCaps,
      ...(managedLabel!==undefined?['managed:hub-claude:opus:medium:v1']:[])])].sort();
    const requiredCapabilities = memoryMb === undefined || requestedCapabilities.includes(SESSION_MEMORY_CAPABILITY)
      ? requestedCapabilities : [...requestedCapabilities, SESSION_MEMORY_CAPABILITY].sort();
    if(requiredCapabilities.length>32)return error('invalid_required_capabilities',400);
    const overrideReason = typeof reasonInput === 'string' ? reasonInput.trim() : undefined;
    const requestedRoute = {
      machine_id: machineInput ?? null, engine: engineInput ?? null, model: modelInput ?? null,
      effort: effortInput ?? null, override_reason: overrideReason ?? null,
      required_capabilities: requestedCapabilities, with_goal: withGoal,
      ...(purpose !== 'implement' ? { purpose } : {}),
      ...(intakeWorktree !== undefined ? { intake_worktree: intakeWorktree } : {}),
      ...(verificationOf!==undefined?{verification_of_session_id:verificationOf,verification_origin_session_id:verificationOrigin,
        verification_attempt:Number(verificationAttempt),exclude_policy_ids:excludedPolicyIds,verification_summary:body.verification_summary??'',...(verificationRound?{verification_round:verificationRound}:{})}:{}),
      ...(fallbackStart&&excludedPolicyIds.length?{exclude_policy_ids:excludedPolicyIds}:{}),
      ...(excludedMachineIds?{exclude_machine_ids:excludedMachineIds}:{}),
      ...(managedLabel!==undefined?{managed_credential_label:managedLabel}:{}),
    };
    // Workshop fallback changes only placement. The original start digest must
    // still recover a saga committed by the webhook before the fallback shipped.
    const digest = await sha256Hex(JSON.stringify(assignment ?? {
      intake_id: intakeId, criteria, workspace, prompt, interactive,with_goal:withGoal, timeout_seconds: Number(timeoutSeconds), route: requestedRoute,
      ...(body.memory_mb !== undefined ? { memory_mb: body.memory_mb } : {}),
      ...(typeof cloneUrl === 'string' ? { repository_clone_url: cloneUrl } : {}),
    }));
    const scope = `session:start:${intakeId}`;
    const prior = this.idempotent(scope, key, digest);
    if (prior instanceof Response) return prior;
    if (prior) {
      const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id = ?', prior.operation_id as string);
      return saga ? this.startResponse(saga,200) : error('dispatch_state_unavailable', 503);
    }
    if (assignment) {
      if (assignment.expected_version !== intake.updated_at) return error('intake_version_conflict', 409);
      if (assignment.force !== true) {
        const blocked = await this.assignmentBlockers(request, intake);
        if (blocked.length) return json({error: 'intake_dependencies_unresolved', blocked_by: blocked}, 409);
      }
    }

    const operationHash = await sha256Hex(JSON.stringify(['hub2-start-operation-v1',intake.project,intakeId,key]));
    const operationId = `${operationHash.slice(0,8)}-${operationHash.slice(8,12)}-5${operationHash.slice(13,16)}-a${operationHash.slice(17,20)}-${operationHash.slice(20,32)}`;
    const sessionHash = await sha256Hex(JSON.stringify(['hub2-start-session-v1',intake.project,intakeId,key]));
    const sessionId = `${sessionHash.slice(0,8)}-${sessionHash.slice(8,12)}-5${sessionHash.slice(13,16)}-a${sessionHash.slice(17,20)}-${sessionHash.slice(20,32)}`;
    const constraintAncestors=await this.remoteModelAncestors(intakeId);
    const modelConstraints=this.modelConstraintSnapshot(intakeId,constraintAncestors);
    // An explicit owner/operator model choice is a pin; Hub's own recovery starts
    // carry engine/model only to repeat a route and re-assert a pin via model_pin.
    const modelPin=typeof modelInput==='string'&&(!fallbackStart||body.model_pin===true);
    // A recovery start repeats engine/model only for continuity (intake 8146b538): when
    // that route's account is confirmed exhausted it switches route like the existing
    // repick. An operator pin keeps its accurate refusal and the managed contract never falls back.
    const quotaRouteRepeat=fallbackStart&&!modelPin&&typeof modelInput==='string'&&managedLabel===undefined;
    const quotaExhausted:PickDiagnostics['excluded']=[];
    // The operator's start canary owns its cleanup. Bind the exemption to the
    // helper's matching title and key and its auto-created intake.
    const canaryRun = hasScope(actor, 'operator:admin') && purpose === 'review' && !interactive && absoluteWorkspace && machineInput
      ? /^canary-([0-9a-f]{12}(?:-[0-9a-f]{12})?)$/.exec(key)?.[1] : undefined;
    const startCanary = canaryRun !== undefined
      && (intake.title === `hub-canary-full-${canaryRun}` || intake.title === `hub-canary-shell-${canaryRun}`)
      // The CLI's Idempotency-Key header overrides the generated create body key.
      && !!this.db.one("SELECT 1 FROM idempotency WHERE scope='intake:create' AND request_key IN (?,?) AND json_extract(response_json,'$.id')=?",
        key, key+':intake', intakeId);
    let route: PickedRoute;
    let diagnostics:PickDiagnostics;
    let launchWorkspace = workspace;
    let launchCloneUrl = typeof cloneUrl === 'string' ? cloneUrl : undefined;
    if (typeof engineInput === 'string' && engineInput.toLowerCase() === 'shell') {
      if (!actor) return error('forbidden', 403);
      // Interactive shells are default-deny with no admin exception: an
      // authenticated operator (holding operator:admin from standard Hub
      // login/device approval, or shell:start) needs an explicit per-host
      // grant in shell_grants. Admin rights administer grants (/api/shell-grants)
      // and do not bypass the grant check. Legacy headless shells stay
      // admin-only, unchanged.
      const isAdmin = !interactive && hasScope(actor, 'operator:admin');
      if (interactive) {
        if (actor.kind !== 'operator') return error('forbidden', 403);
        if (!hasScope(actor, 'operator:admin') && !hasScope(actor, 'shell:start')) return error('forbidden', 403);
      } else if (!isAdmin) {
        return error('forbidden', 403);
      }
      const hostIds = new Set<string>();
      if (typeof machineInput === 'string') {
        if (!isAdmin) {
          const check = await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch(
            'https://control.internal/_internal/shell-grants/check',
            { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ actor_id: actor.id, machine_id: machineInput }) },
          );
          const granted = check.ok && ((await check.json()) as { granted?: boolean }).granted === true;
          if (!granted) return error('forbidden', 403, 'explicit shell grant required for this user and host');
        }
        hostIds.add(machineInput);
      } else if (!isAdmin) {
        const granted = await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch(
          'https://control.internal/_internal/shell-grants/hosts',
          { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ actor_id: actor.id }) },
        );
        if (!granted.ok) return error('model_picker_data_unavailable', 503);
        const { machine_ids } = (await granted.json()) as { machine_ids?: string[] };
        for (const id of machine_ids || []) if (typeof id === 'string') hostIds.add(id);
        if (!hostIds.size) return error('forbidden', 403, 'explicit shell grant required for this user and host');
      } else {
        let after = '';
        do {
          const response = await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch(
            'https://control.internal/api/directory?kind=machines&limit=50' + (after ? '&after=' + encodeURIComponent(after) : ''),
            { headers: { 'x-hub2-actor': JSON.stringify(actor) } });
          if (!response.ok) return error('model_picker_data_unavailable', 503);
          const page = await response.json() as { items?: Array<{ id: string }>; next?: string | null };
          for (const item of page.items || []) if (typeof item.id === 'string') hostIds.add(item.id);
          const next = page.next || '';
          if (next && next <= after) return error('machine_directory_invalid_cursor', 503);
          after = next;
        } while (after);
      }
      const hosts = await Promise.all([...hostIds].sort().map(async machine_id => {
        const response = await this.env.MACHINES.get(this.env.MACHINES.idFromName(machine_id)).fetch('https://machine.internal/_internal/routing', {
          headers: { 'x-hub2-actor': JSON.stringify(actor) },
        });
        if (!response.ok) throw new HttpError('model_picker_data_unavailable', 503);
        const host = await response.json() as { connected?: boolean; last_seen?: number; capabilities?: string[]; engines?: string[]; os?: string };
        return { machine_id, os: typeof host.os === 'string' ? host.os : '', connected: host.connected === true, last_seen: host.last_seen ?? null,
          capabilities: Array.isArray(host.capabilities) ? host.capabilities : [],
          engines: Array.isArray(host.engines) ? host.engines : [],
          age_ms: typeof host.last_seen === 'number' ? Math.max(0, Date.now() - host.last_seen) : null };
      }));
      const connected = hosts.filter(host => host.connected);
      if (!connected.length) return error('no_connected_host', 503, JSON.stringify({ machines: hosts }));
      const shellHosts = connected.filter(host => host.engines.includes('shell'));
      if (!shellHosts.length) return error('engine_not_advertised', 503, JSON.stringify({
        machines: connected.map(host => host.machine_id), engines: ['shell'],
      }));
      const modeHosts = interactive
        ? shellHosts.filter(host => hostSupportsEngineMode(host, 'shell', 'interactive'))
        : shellHosts;
      // An absolute path exists only on hosts of its own path family; a host with an unknown OS never gets one.
      const pathFamily = (/^[A-Za-z]:[\\/]/.test(workspace) || /^(?:\/\/|\\\\)[^/\\]/.test(workspace)) ? 'windows' : workspace.startsWith('/') ? 'posix' : null;
      const eligible = pathFamily
        ? modeHosts.filter(host => { const os = host.os.toLowerCase().replace(/^unknown$/, ''); return !!os && (os === 'windows') === (pathFamily === 'windows'); })
        : modeHosts;
      if (!eligible.length && modeHosts.length) return error('workspace_host_os_mismatch', 409,
        `workspace path is a ${pathFamily} path and no eligible host runs that OS: ${modeHosts.map(host => `${host.machine_id}=${host.os || 'unknown'}`).join(', ')}`);
      if (!eligible.length) {
        return error('launcher_capability_unavailable_interactive', 409, 'shell supports headless only; interactive is not advertised on any target host');
      }
      // A retry prefers any other connected host; the failed machine is only
      // reused when no alternative is connected at all.
      const selected = excludedMachineIds?.length
        ? eligible.find(host => !excludedMachineIds!.includes(host.machine_id)) ?? eligible[0]
        : eligible[0];
      route = {
        machine_id: selected.machine_id, engine: 'shell', model: 'shell', account_id: '', policy_id: 'operator-shell',
        policy_version: 1, override_reason: overrideReason ?? null, weight: 1, quota_remaining: 0,
        required_capabilities: [interactive ? 'interactive' : 'headless', ...requiredCapabilities],
      };
      diagnostics={pool:[{policy_id:route.policy_id,engine:route.engine,model:route.model,
        effort:route.effort??null,weight:1,share:1}],excluded:[]};
    } else {
      // When leaving the previous host, resolve the registered repository on
      // the new host rather than carrying over a host-local checkout path.
      const recoveryRepo = typeof recoveryLaunch?.workspace === 'string' && QUALIFIED_REPOSITORY_WORKSPACE.test(recoveryLaunch.workspace)
        ? recoveryLaunch.workspace : undefined;
      // A retry/continuation inherits the previous host's resolved checkout path; the portable form is the
      // requested qualified-repository token or workspace label, which each host resolves for itself.
      const recoveryLabel = typeof recoveryLaunch?.workspace === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(recoveryLaunch.workspace)
        && recoveryLaunch.workspace.toLowerCase() !== 'scratch' ? recoveryLaunch.workspace : undefined;
      const portableWorkspace = recoveryRepo ?? recoveryLabel ?? (typeof machineInput === 'string' ? workspace : undefined);
      const hostFallback = recoveryLaunch && portableWorkspace !== undefined && portableWorkspace !== workspace ? {
        workspace: portableWorkspace,
        repository_clone_url: recoveryRepo ? repositoryCloneUrl(recoveryLaunch.repository_clone_url) : launchCloneUrl,
      } : recoveryLaunch && typeof machineInput === 'string' ? {
        workspace, repository_clone_url: launchCloneUrl,
      } : undefined;
      const pickInput:PickInput={
          ...(startCanary ? { start_canary: true } : {}),
          ...(modelConstraints.length?{model_constraints:modelConstraints.map(row=>row.constraint)}:{}),
          ...(typeof machineInput === 'string' ? { machine_id: machineInput } : {}),
          ...(typeof engineInput === 'string' ? { engine: engineInput } : {}),
          ...(typeof modelInput === 'string' ? { model: modelInput } : {}),
          ...(typeof effortInput === 'string' ? { effort: effortInput } : {}),
          ...(typeof body.tier === 'string' ? { tier: body.tier } : {}),
          ...(overrideReason ? { override_reason: overrideReason } : {}),
          ...(verificationOf!==undefined?{exclude_policy_ids:excludedPolicyIds}:{}),
          ...(fallbackStart&&excludedPolicyIds.length?{exclude_policy_ids:excludedPolicyIds}:{}),
          interactive, purpose, with_goal: withGoal, required_capabilities: requiredCapabilities, workspace,
          ...(typeof cloneUrl === 'string' ? { repository_clone_url: cloneUrl } : {}),
          ...(managedLabel!==undefined?{managed_credential_label:'hub-claude' as const}:{}),
          ...(workshopFallback ? { workshop_preparation_fallback: true } : {}),
          ...(recoveryLaunch ? { require_healthy_engine: true } : {}),
          ...(hostFallback ? { host_fallback: hostFallback } : {}),
      };
      // Old starts can have a committed Opus-only draw even if their saga never
      // persisted. Use a new draw identity for the fallback-aware input.
      const drawIdentity={project_id:intake.project,
        operation_id:workshopFallback ? operationId + ':workshop-preparation' : operationId,attempt:0 as const};
      try{
        const picked=await pickCommittedModelRoute(this.env,pickInput,drawIdentity);
        if (picked.used_host_fallback && hostFallback) {
          launchWorkspace = hostFallback.workspace;
          launchCloneUrl = hostFallback.repository_clone_url;
        }
        route=picked.route;diagnostics=picked.diagnostics;
      }catch(caught){
        if(!quotaRouteRepeat||!(caught instanceof HttpError)||caught.code!=='model_quota_exhausted')throw caught;
        quotaExhausted.push(...quotaExhaustedRefusal(caught.detail));
        const {machine_id:_repeatedMachine,engine:_repeatedEngine,model:_repeatedModel,effort:_repeatedEffort,...switched}=pickInput;
        // The switched input has its own digest, so it commits under its own draw key. A start that did
        // not persist (capacity refusal, crash before the saga) retries the same operation: the repeat
        // draw is evaluated again and this draw replays instead of colliding with it (picker_draw_conflict).
        const picked=await pickCommittedModelRoute(this.env,switched,{...drawIdentity,operation_id:operationId+':quota-switch'});
        route=picked.route;diagnostics=picked.diagnostics;
      }
      if(verificationOf!==undefined){
        const originalLaunch=this.parse(verificationOriginal!.launch_spec_json) as JsonRecord;
        const sameModel=String(route.engine).toLowerCase()===String(originalLaunch.engine).toLowerCase()
          &&String(route.model).toLowerCase()===String(originalLaunch.model).toLowerCase();
        if(sameModel||/(?:astra|haiku)/i.test(`${route.policy_id} ${route.model}`))return error('independent_verification_route_unavailable',503);
      }
    }
    // Deep tier and high/max effort burn quota and need an explicit reason; Haiku and Luna run at max by default and are exempt.
    const effortRoute=route.effort==='high'||route.effort==='max'&&!/haiku|luna/i.test(route.model);
    const deepTier=typeof body.tier==='string'&&['deep','complex','serious'].includes(body.tier.toLowerCase());
    if(route.engine.toLowerCase()!=='shell'&&!fallbackStart&&verificationOf===undefined&&!overrideReason&&(deepTier||effortRoute))
      return error('start_reason_required',409,START_REASON_REFUSAL);
    if(managedLabel!==undefined){
      if(route.engine!=='claude'||route.model!=='opus'||route.effort!=='medium'||route.account_id!=='claude')
        return error('invalid_managed_credential_route',400);
      // General picker capabilities are preferences. This explicit delivery
      // contract cannot fall back to a host that silently drops the selector.
      const response=await this.env.MACHINES.get(this.env.MACHINES.idFromName(route.machine_id)).fetch(
        'https://machine.internal/_internal/routing',{headers:{'x-hub2-actor':JSON.stringify(actor)}});
      if(!response.ok)return error('managed_exec_unavailable',503);
      const host=await response.json() as JsonRecord;
      if(host.connected!==true||!Array.isArray(host.capabilities)||!host.capabilities.includes('managed:hub-claude:opus:medium:v1'))
        return error('managed_exec_unavailable',409);
    }
    if (absoluteWorkspace && launchWorkspace === workspace) {
      try {
        const preflightResponse = await this.env.MACHINES.get(this.env.MACHINES.idFromName(route.machine_id)).fetch(
          'https://machine.internal/_internal/workspace-preflight',
          { method: 'POST', headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) }, body: JSON.stringify({ workspace }) },
        );
        if (preflightResponse.ok) {
          const preflight = await preflightResponse.json() as { checked?: boolean; ok?: boolean; reason?: string; detail?: string };
          if (preflight.checked === true && preflight.ok === false)
            return error(preflight.reason || 'workspace_unavailable', 400, preflight.detail || 'path does not exist; Hub will not create it');
        }
      } catch {}
    }
    const picker=buildStartPickerEvidence(route,diagnostics);
    const raced = this.idempotent(scope, key, digest);
    if (raced instanceof Response) return raced;
    if (raced) {
      const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id = ?', raced.operation_id as string);
      return saga ? this.startResponse(saga,200) : error('dispatch_state_unavailable', 503);
    }
    const accountId = route.engine.toLowerCase() === 'shell' ? null : route.account_id;
    const standingRole = isStandingRoleLaunch({ interactive, key, reason: overrideReason });
    const completionControlled = route.engine.toLowerCase() !== 'shell' && !intake.schedule_id && !startCanary && !standingRole;
    const orchestrator = isOrchestratorLaunch({ interactive, with_goal: withGoal, purpose, engine: route.engine })
      && (hasScope(actor, 'operator:admin')
        || ((actor?.id === COMPLETION_ACTOR || actor?.id === RETRY_ACTOR) && body.orchestrator === true));
    const launchSpec = {
      workspace: launchWorkspace, engine: route.engine, model: route.model, ...(route.effort ? { effort: route.effort } : {}),
      prompt, interactive, purpose, with_goal:withGoal, timeout_seconds: Number(timeoutSeconds), start_deadline_at: Date.now()+120_000,
      ...(memoryMb !== undefined ? { memory_mb: memoryMb } : {}),
      ...(orchestrator ? { orchestrator: true } : {}),
      ...(standingRole ? { standing_role: true } : {}),
      ...(startCanary ? { start_canary: true } : {}),
      ...(intakeWorktree !== undefined ? { intake_worktree: intakeWorktree } : {}),
      ...(exactCwd ? { exact_cwd: true } : {}),
      ...(launchCloneUrl !== undefined ? { repository_clone_url: launchCloneUrl } : {}),
      ...(route.engine.toLowerCase() === 'shell' ? { shell_reason: overrideReason, ...(interactive && actor ? { shell_actor_id: actor.id } : {}) } : {}),
      ...(overrideReason&&route.engine.toLowerCase()!=='shell'?{start_reason:overrideReason}:{}),
      ...(managedLabel!==undefined?{managed_credential_label:managedLabel}:{}),
    };
    let contractOmitted = false;
    if (completionControlled) {
      // Verifiers receive their own verdict contract; the implementation
      // contract would ask them to submit a worker completion claim instead.
      const rev = this.acRevision(this.parse(intake.source_json) as JsonRecord | null);
      launchSpec.prompt = verificationOf!==undefined
        ? fitPromptToLaunchBudget(prompt, { ...launchSpec, prompt: '' }, intakeId, rev)
        : promptWithContract(prompt, { ...launchSpec, prompt: '' }, intakeId, sessionId, criteria as string[], rev, this.prOrderedWork(intake));
      // The Machine counts the escaped JSON; a start that fits today must still fit.
      if (new TextEncoder().encode(JSON.stringify(launchSpec)).byteLength > LAUNCH_SPEC_LIMIT) { launchSpec.prompt = fitPromptToLaunchBudget(prompt, { ...launchSpec, prompt: '' }, intakeId, rev); contractOmitted = true; }
    }
    const now = Date.now();
    const machineId = route.machine_id;
    const cap = await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/check', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) },
      body: JSON.stringify({ operation_id: operationId, session_id: sessionId }),
    });
    if (!cap.ok) return cap;
    try {
      this.transaction(() => {
        const current = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
        if (assignment && current?.updated_at !== assignment.expected_version)
          throw new HttpError('intake_version_conflict', 409);
        if(JSON.stringify(this.modelConstraintSnapshot(intakeId,constraintAncestors))!==JSON.stringify(modelConstraints))
          throw new HttpError('intake_model_constraints_changed',409);
        if (current && continuationOf !== undefined && current.session_id !== continuationOf)
          throw new HttpError('intake_already_assigned', 409, 'continuation superseded');
        if((reevaluationStart||endReview)&&(!current||current.session_id!==verificationOf
          ||current.final_evidence_json!==intake.final_evidence_json
          ||current.acceptance_criteria_json!==intake.acceptance_criteria_json))
          throw new HttpError('verification_start_stale',409);
      const allowedVerification=verificationOf!==undefined&&current?.session_id===verificationOf
        &&(['completed-awaiting-review','failed'].includes(current.status)||current.status==='open'&&reevaluationStart);
      if (!current || (!allowedVerification&&current.status !== 'open' && !(current.status === 'queued' && current.session_id === null)&&!this.retryableFailure(current)))
          throw new HttpError('intake_already_assigned', 409, !current ? undefined : ['queued','running'].includes(current.status)||current.status==='failed'
            ? `intake is ${current.status} with session ${current.session_id}; stop it first (hub sessions stop ${current.session_id}), then start again on this intake`
            : `intake is ${current.status}; reopen it first (hub intake update ${current.id} --status open), then start again on this intake`);
        this.db.run(`INSERT INTO dispatch_sagas(operation_id, request_digest, request_key, intake_id, session_id, machine_id, account_id, attempt_operation_id, launch_spec_json, routing_json, epoch, state, attempt, next_action_at, last_reason, created_at, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending_machine', 0, ?, NULL, ?, ?)`, operationId, digest, key, intakeId, sessionId, machineId, accountId, `${operationId}:0`, JSON.stringify(launchSpec), JSON.stringify({...route,...(modelConstraints.length?{model_constraint_sources:modelConstraints}:{}),attempted_policy_ids:[route.policy_id],picker,initial_picker:picker,...(modelPin?{model_pin:{engine:route.engine,model:route.model,...(route.effort?{effort:route.effort}:{})}}:{}),...(completionControlled?{completion_contract:true}:{}),...(fallbackStart&&excludedPolicyIds.length?{exclude_policy_ids:excludedPolicyIds}:{}),...(verificationOf!==undefined?{acceptance_verification:true,verification_of_session_id:verificationOf,verification_origin_session_id:verificationOrigin,verification_attempt:Number(verificationAttempt),exclude_policy_ids:excludedPolicyIds,verification_summary:body.verification_summary??'',...(verificationRound?{verification_round:verificationRound}:{})}:{}),...(contractOmitted?{completion_contract_omitted:'launch_budget'}:{})}), now + 30_000, now, now);
        // A Hub continuation keeps the original requester as the assigned actor.
        const assignedActor=verificationOf!==undefined?current.assigned_actor_id??actor?.id??'operator'
          :continuationOf!==undefined?current.assigned_actor_id??actor?.id??'operator':actor?.id||'operator';
        const at = Math.max(now, current.updated_at + 1);
        this.db.run("UPDATE intakes SET status = 'queued', assigned_machine_id = ?, assigned_actor_id = ?, session_id = ?, final_evidence_json=NULL, updated_at = ? WHERE id = ?", machineId, assignedActor, sessionId, at, intakeId);
        this.appendEvent(intakeId, `start:${operationId}:requested`, actor?.id || 'operator', 'session_start_requested', {
          operation_id: operationId, session_id: sessionId, machine_id: machineId, account_id: accountId, routing_decision: route,...(current.status==='failed'?{retry_of_session:current.session_id}:{}),
          ...(assignment?.provenance !== undefined ? { provenance: assignment.provenance } : {}),
        }, at);
        if (assignment?.context) {
          this.appendEvent(intakeId, 'context:' + intakeId + ':' + key, assignedActor, 'intake_context_updated',
            { ...this.intakeContext(intakeId), ...assignment.context }, at);
        }
        // The repeated route was refused for confirmed exhausted quota and this
        // start switched route; name both so the switch is visible on the intake.
        if(quotaExhausted.length)this.appendEvent(intakeId,`quota-fallback:${operationId}`,actor?.id||'operator','model_route_quota_fallback',
          {session_id:sessionId,reason:'quota_exhausted',excluded:quotaExhausted,next_policy_id:route.policy_id,engine:route.engine,model:route.model},now);
        this.supersedeHubFailureContext(intakeId,sessionId,current.session_id,operationId,now,standingRole);
        this.db.run('INSERT INTO idempotency(scope, request_key, request_digest, response_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)',
          scope, key, digest, JSON.stringify({ operation_id: operationId }), now, now + 180 * 24 * 60 * 60_000);
      });
    } catch (caught) {
      await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ operation_id: operationId, session_id: sessionId }),
      }).catch(() => undefined);
      if (caught instanceof HttpError) return error(caught.code, caught.status, caught.detail);
      return error('dispatch_persist_failed', 503);
    }
    return operationId;
  }

  private async dispatchSaga(operationId: string): Promise<boolean> {
    try {
      await this.dispatchSagaEffects(operationId, this.env);
      return true;
    } catch (caught) {
      if (!(caught instanceof HttpError)) console.error('[hub2] dispatch saga failed:', caught);
      const current = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId);
      if (current && ['pending_machine', 'staged'].includes(current.state)) await this.deferSaga(current, 'dispatch_unavailable');
      await this.scheduleNext();
      return false;
    }
  }

  private async dispatchSagaEffects(operationId: string, env: Hub2Env): Promise<void> {
    const initial = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId);
    if (!initial || !['pending_machine', 'staged'].includes(initial.state)) return;
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', initial.intake_id);
    if (!intake) {
      this.db.run("UPDATE dispatch_sagas SET state='needs_attention', next_action_at=NULL, last_reason='intake_missing', updated_at=? WHERE operation_id=?", Date.now(), operationId);
      return;
    }
    try {
      const participants=[intake.owner_actor_id,intake.assigned_actor_id].filter((v):v is string=>!!v);
      if (!initial.route_registered&&!await this.registerControlRoute('session', initial.session_id, initial.machine_id, intake.project, participants,intake.id, env)) {
        await this.deferSaga(initial, 'session_route_registration_pending');
        return;
      }
      if(!initial.route_registered)this.db.run('UPDATE dispatch_sagas SET route_registered=1 WHERE operation_id=?',initial.operation_id);
    } catch {
      await this.deferSaga(initial, 'session_route_registration_uncertain');
      return;
    }
    for (let step = 0; step < 3; step++) {
      const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId);
      if (!saga || !['pending_machine', 'staged'].includes(saga.state)) return;
      try {
        const outcome = await advanceDispatch(env, {
          state: saga.state as 'pending_machine' | 'staged',
          operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id,
          dispatch_id: saga.operation_id, attempt: saga.attempt,
          session_id: saga.session_id, machine_id: saga.machine_id,
          account_id: saga.account_id, epoch: saga.epoch,
          request_digest: saga.request_digest, project_id: intake.project, intake_id: intake.id,
          title: intake.title, acceptance_criteria: this.parse(intake.acceptance_criteria_json),
          launch: this.parse(saga.launch_spec_json),
          picker: normalizeStartPickerEvidence((this.parse(saga.routing_json) as JsonRecord|null)?.picker),
        });
        if (!outcome.ok) { await this.deferSaga(saga, outcome.reason); return; }
        const now = Date.now();
        if (outcome.state === 'staged') {
          this.transaction(() => {
            this.db.run("UPDATE dispatch_sagas SET state='staged', epoch=?, retry_count=0, next_action_at=?, last_reason=NULL, updated_at=? WHERE operation_id=? AND state='pending_machine'",
              outcome.epoch, now + 30_000, now, operationId);
            this.appendEvent(intake.id, `start:${operationId}:staged`, 'hub2-dispatch', 'session_staged', { session_id: saga.session_id, machine_id: saga.machine_id, epoch: outcome.epoch }, now);
          });
          continue;
        }
        this.transaction(() => {
          this.db.run("UPDATE dispatch_sagas SET state='offered', retry_count=0, next_action_at=NULL, last_reason=NULL, updated_at=? WHERE operation_id=? AND state='staged'", now, operationId);
          this.appendEvent(intake.id, `start:${operationId}:offered`, 'hub2-dispatch', 'session_offered', { session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch }, now);
        });
        return;
      } catch {
        await this.deferSaga(saga, 'dispatch_step_uncertain');
        return;
      }
    }
  }

  private async failDispatch(saga: SagaRow, reason: string): Promise<void> {
    const now=Date.now();
    const applied=this.transaction(()=>{
      const current=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
      if(!current||current.state==='complete'||current.native_id)return false;
      this.db.run("UPDATE dispatch_sagas SET state='complete',next_action_at=NULL,last_reason=?,updated_at=? WHERE operation_id=?",reason,now,saga.operation_id);
      const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=? AND session_id=?',saga.intake_id,saga.session_id);
      const completion=intake&&this.completionControlled(current)?this.completionOutcome(intake,saga,undefined,'launch_failed',false,true,now):undefined;
      this.db.run("UPDATE intakes SET status='failed',final_evidence_json=?,updated_at=? WHERE id=? AND session_id=?",
        JSON.stringify({launch_failed:true,native_id_absent:true,reason,session_id:saga.session_id,operation_id:saga.operation_id,...(completion?{completion}:{auto_retry:this.failedRetryMarker(saga.intake_id,now)})}),now,saga.intake_id,saga.session_id);
      this.appendEvent(saga.intake_id,`dispatch-failed:${saga.attempt_operation_id}`, 'hub2-dispatch','session_launch_failed',
        {session_id:saga.session_id,reason},now);
      return true;
    });
    if(!applied)return;
    await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:saga.operation_id,session_id:saga.session_id}),
    }).catch(()=>undefined);
    console.error('[hub2] DISPATCH_FAILED',JSON.stringify({session_id:saga.session_id,reason}));
  }

  private async deferSaga(saga: SagaRow, reason: string): Promise<void> {
    const now = Date.now();
    const retryCount = saga.retry_count + 1;
    if(retryCount>=10||now-saga.created_at>=120_000){
      await this.failDispatch(saga,now-saga.created_at>=120_000?'host_no_response':'dispatch_retries_exhausted');
      return;
    }
    const delayMs = Math.min(15 * 60_000, 1_000 * 2 ** Math.min(retryCount, 9));
    this.transaction(() => {
      this.db.run('UPDATE dispatch_sagas SET retry_count=?, next_action_at=?, last_reason=?, updated_at=? WHERE operation_id=? AND state=?',
        retryCount, Math.min(now + delayMs,saga.created_at+120_000), reason.slice(0, 100), now, saga.operation_id, saga.state);
    });
  }

  private async deferSagaUntil(operationId: string, retryAt: number, reason: string): Promise<void> {
    const now = Date.now();
    const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId);
    if (!saga || !['pending_machine', 'staged'].includes(saga.state)) return;
    this.transaction(() => {
      this.db.run('UPDATE dispatch_sagas SET next_action_at=?,last_reason=?,updated_at=? WHERE operation_id=? AND state=?',
        retryAt, reason.slice(0, 100), now, operationId, saga.state);
    });
  }


  private async requeueInternal(request: Request): Promise<Response> {
    const body = await bodyObject(request, 4096);
    if (typeof body.operation_id !== 'string' || typeof body.attempt_operation_id !== 'string'
      || typeof body.session_id !== 'string' || typeof body.machine_id !== 'string'
      || !Number.isSafeInteger(body.epoch) || !Number.isSafeInteger(body.offer_expires_at)
      || !Number.isSafeInteger(body.observed_at) || Number(body.observed_at) < Number(body.offer_expires_at)
      || body.proof_kind !== 'offer-expired-unclaimed') return error('invalid_unclaimed_offer_proof', 400);
    const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', body.operation_id);
    if (!saga || saga.session_id !== body.session_id || saga.machine_id !== body.machine_id
      || saga.attempt_operation_id !== body.attempt_operation_id || saga.epoch !== body.epoch || saga.state !== 'offered') {
      return error('stale_offer_expiry', 409);
    }
    await this.failDispatch(saga,'host_no_response');
    await this.scheduleNext();
    return json({ok:true,retry_scheduled:false,failed:true,reason:'host_no_response'});
  }

  private async claimInternal(request: Request): Promise<Response> {
    const body = await bodyObject(request, 8192);
    if (typeof body.operation_id !== 'string' || typeof body.attempt_operation_id !== 'string'
      || typeof body.session_id !== 'string' || typeof body.machine_id !== 'string' || !Number.isSafeInteger(body.epoch)) return error('invalid_claim', 400);
    const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', body.operation_id);
    if (!saga || saga.session_id !== body.session_id || saga.machine_id !== body.machine_id
      || saga.attempt_operation_id !== body.attempt_operation_id || saga.epoch !== body.epoch) return error('stale_claim', 409);
    const binding=this.workspaceBinding(saga,body.workspace_binding);
    if (saga.state==='complete' && ['host_inventory_stale','native_inventory_absent'].includes(String(saga.last_reason))) return json({claimed:false,lost:true,duplicate:true});
    if (saga.state === 'claimed' || saga.state === 'admitted' || saga.state === 'running') {
      this.transaction(()=>this.pinWorkspaceBinding(saga,binding));
      return json({ claimed: true, duplicate: true });
    }
    if (saga.state !== 'offered') return error('offer_not_claimable', 409);
    const now = Date.now();
    this.transaction(() => {
      this.pinWorkspaceBinding(saga,binding);
      this.db.run("UPDATE dispatch_sagas SET state='admitted', next_action_at=NULL, updated_at=? WHERE operation_id=? AND state='offered' AND attempt_operation_id=? AND epoch=?",
        now, saga.operation_id, saga.attempt_operation_id, saga.epoch);
      this.appendEvent(saga.intake_id, `claim:${saga.attempt_operation_id}:${saga.epoch}`, `machine:${saga.machine_id}`, 'session_claimed',
        { session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch }, now);
    });
    return json({ claimed: true });
  }

  private async legacyLaunchUnobserved(body:JsonRecord,reaped:boolean):Promise<Response>{
    if(!reaped||body.launch_failed!==true||body.native_outcome!=='unconfirmed'||body.failure_kind!=='legacy_census_absent'
      ||body.native_id!==null||body.native_exit_confirmed!==undefined||body.no_dispatch!==undefined||body.exit_code!==undefined
      ||typeof body.operation_id!=='string'||typeof body.attempt_operation_id!=='string'||typeof body.session_id!=='string'
      ||typeof body.machine_id!=='string'||!Number.isSafeInteger(body.epoch)
      ||typeof body.evidence_digest!=='string'||!/^[0-9a-f]{64}$/.test(body.evidence_digest))
      return error('invalid_legacy_launch_failure',400);
    const evidence=body.evidence;
    if(!evidence||typeof evidence!=='object'||Array.isArray(evidence)
      ||(evidence as JsonRecord).source!=='aplexer_all_registry_census'||(evidence as JsonRecord).complete!==true
      ||(evidence as JsonRecord).match_count!==0||(evidence as JsonRecord).dispatch_provenance!=='legacy_unknown')
      return error('invalid_legacy_census',400);
    const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',body.operation_id);
    if(!saga||saga.session_id!==body.session_id||saga.intake_id!==body.intake_id)return error('stale_legacy_launch_failure',409);
    const exact=saga.attempt_operation_id===body.attempt_operation_id&&saga.epoch===body.epoch&&saga.machine_id===body.machine_id;
    const attemptText=body.attempt_operation_id.startsWith(saga.operation_id+':')?body.attempt_operation_id.slice(saga.operation_id.length+1):'';
    const olderAttempt=!exact&&/^(0|[1-9][0-9]*)$/.test(attemptText)&&Number(attemptText)<saga.attempt;
    if(!exact&&!olderAttempt||exact&&saga.native_id!==null)return error('stale_legacy_launch_failure',409);
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',saga.intake_id);
    if(!intake)return error('intake_not_found',404);
    const terminalObservation=exact&&saga.state==='complete'
      &&['legacy_launch_unobserved','host_no_response','launch_timeout_no_native','host_launch_refused','stop_confirmed','dead','idle'].includes(String(saga.last_reason));
    const intakeMatches=intake.session_id===saga.session_id&&intake.assigned_machine_id===saga.machine_id;
    const historical=olderAttempt||!intakeMatches||terminalObservation;
    const key='legacy-unobserved:'+body.attempt_operation_id+':'+body.epoch;
    const accepted=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE task_id=? AND event_key=?',saga.intake_id,key);
    const binding=exact?this.workspaceBinding(saga,body.workspace_binding):undefined;
    if(!accepted){
      const launch=this.parse(saga.launch_spec_json) as JsonRecord|null;
      if(!exact||!launch||!boundedString(launch.workspace,1024)||boundWorkspace(launch,binding)!==(evidence as JsonRecord).workspace)
        return error('legacy_launch_workspace_unverified',409);
    }
    const payload={session_id:body.session_id,machine_id:body.machine_id,attempt_operation_id:body.attempt_operation_id,
      epoch:body.epoch,reason:'legacy_launch_unobserved',launch_failed:true,native_outcome:'unconfirmed',
      failure_kind:'legacy_census_absent',native_id:null,evidence,evidence_digest:body.evidence_digest,historical};
    const encoded=JSON.stringify(payload),now=Date.now();
    this.transaction(()=>{
      const current=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
      if(!current||current.attempt_operation_id!==saga.attempt_operation_id||current.epoch!==saga.epoch||current.state!==saga.state
        ||current.machine_id!==saga.machine_id||current.native_id!==saga.native_id||current.launch_spec_json!==saga.launch_spec_json)
        throw new HttpError('stale_legacy_launch_failure',409);
      if(exact)this.pinWorkspaceBinding(saga,binding);
      const prior=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE task_id=? AND event_key=?',saga.intake_id,key);
      if(prior){
        if(JSON.stringify({...this.parse(prior.body_json) as JsonRecord,historical})!==encoded)
          throw new HttpError('legacy_launch_failure_conflict',409);
        return;
      }
      if(exact){
        const active=['offered','claimed','admitted'].includes(current.state);
        if(!active&&!terminalObservation)throw new HttpError('stale_legacy_launch_failure',409);
        if(active){
          this.db.run("UPDATE dispatch_sagas SET state='complete',next_action_at=NULL,last_reason='legacy_launch_unobserved',updated_at=? WHERE operation_id=?",now,saga.operation_id);
        }
        if(!historical){
          const previous=this.parse(intake.final_evidence_json) as JsonRecord|null;
          const standingRole=this.isStandingRoleSaga(current);
          const completion=active&&intake.session_id===saga.session_id&&this.completionControlled(current)
            ?this.completionOutcome(intake,saga,undefined,'launch_failed',false,true,now):undefined;
          this.db.run('UPDATE intakes SET status=?,final_evidence_json=?,updated_at=? WHERE id=?',active?'failed':intake.status,
            JSON.stringify({...stripCompletion(previous),...stripCompletion(payload),operation_id:saga.operation_id,...(completion?{completion}:standingRole&&active?{standing_role_down:this.standingRoleDownMarker(saga.session_id,'launch_failed',now)}:{...(active?{auto_retry:this.failedRetryMarker(intake.id,now)}:{})})}),now,intake.id);
        }else if(terminalObservation&&intakeMatches){
          const previous=this.parse(intake.final_evidence_json) as JsonRecord|null;
          this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',
            JSON.stringify({...previous,legacy_launch_recovery:payload}),now,intake.id);
        }
      }
      this.appendEvent(intake.id,key,'machine:'+body.machine_id,'session_launch_failed',payload,now);
    });
    if(exact){
      const released=await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:saga.operation_id,session_id:saga.session_id})});
      if(!released.ok)return error('session_cap_release_pending',503);
    }
    await this.scheduleNext();
    return json({failed:true,native_outcome:'unconfirmed',historical,session_id:saga.session_id});
  }

  private async stoppedInternal(request: Request): Promise<Response> {
    const reaped=new URL(request.url).pathname.endsWith('/reaped');
    const body=await bodyObject(request,12_288);
    if(body.reason==='legacy_launch_unobserved')return this.legacyLaunchUnobserved(body,reaped);
    if(typeof body.operation_id!=='string'||typeof body.attempt_operation_id!=='string'||typeof body.session_id!=='string'
      ||typeof body.machine_id!=='string'||!Number.isSafeInteger(body.epoch)||!['dead','idle','stop_confirmed','launch_timeout_no_native','host_no_response','host_launch_refused','host_inventory_stale','native_inventory_absent'].includes(String(body.reason)))
      return error('invalid_stopped_receipt',400);
    const launchTimedOut=['launch_timeout_no_native','host_no_response'].includes(String(body.reason));
    const launchRefused=body.reason==='host_launch_refused';
    // A launch timeout may carry the host's typed refusal for that exact
    // attempt (intake cfd5d97a); it explains the failure, never changes it:
    // it is kept as host_report_reason, not failure_reason, so the failed-
    // intake retry pass routes a timeout exactly as before.
    const timeoutCause=launchTimedOut&&typeof body.failure_reason==='string'&&/^[a-z_]{1,80}$/.test(body.failure_reason)
      ?{failureReason:body.failure_reason,detail:typeof body.detail==='string'&&body.detail.trim()?`${body.failure_reason}: ${body.detail.trim().slice(0,256)}`:undefined}:undefined;
    const launchFailed=launchTimedOut||launchRefused;
    const lost=['host_inventory_stale','native_inventory_absent'].includes(String(body.reason));
    const nativeAbsent=body.reason==='native_inventory_absent';
    if (lost && (!reaped || body.lost!==true || body.stopped!==undefined
      || typeof body.native_id!=='string' || body.native_id.length<8 || body.native_id.length>128
      || !Number.isSafeInteger(body.observed_at)
      || (nativeAbsent?(!validNativeAbsenceEvidence(body.native_inventory_absence,Number(body.observed_at))
        ||['stopped','reaped','native_exit_confirmed','exit_code','containment_empty'].some(key=>Object.hasOwn(body,key)))
        :(body.inventory_observed_at!==null && (!Number.isSafeInteger(body.inventory_observed_at)
        || Number(body.observed_at)-Number(body.inventory_observed_at)<HOST_INVENTORY_LOST_MS))))) return error('invalid_lost_receipt',400);
    const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',body.operation_id);
    if(!saga||saga.session_id!==body.session_id||saga.machine_id!==body.machine_id)return error('stale_stopped_receipt',409);
    const exactAttempt=saga.attempt_operation_id===body.attempt_operation_id&&saga.epoch===body.epoch;
    const previousAttempt=saga.attempt>0&&body.attempt_operation_id===`${saga.operation_id}:${saga.attempt-1}`&&saga.epoch===body.epoch;
    const pendingRetryStop=!launchTimedOut&&body.reason==='stop_confirmed'&&body.native_id==null&&saga.native_id===null
      &&saga.state==='pending_machine'&&previousAttempt;
    const duplicateRetryStop=!launchTimedOut&&body.reason==='stop_confirmed'&&body.native_id==null&&saga.native_id===null
      &&saga.state==='complete'&&saga.last_reason==='stop_confirmed'&&previousAttempt;
    if(!exactAttempt&&!pendingRetryStop&&!duplicateRetryStop)return error('stale_stopped_receipt',409);
    if (lost && (!exactAttempt || (saga.native_id!==null && saga.native_id!==body.native_id))) return error('stale_lost_receipt',409);
    if (saga.state==='complete' && ['host_inventory_stale','native_inventory_absent'].includes(String(saga.last_reason))) {
      if (!await this.releaseLostCapacity(saga)) return error('session_cap_release_pending',503);
      return json({lost:true,duplicate:true,session_id:saga.session_id});
    }
    if (lost && !['offered','claimed','admitted','running'].includes(saga.state)) return error('stale_lost_receipt',409);
    if(saga.state==='complete')return ['launch_timeout_no_native','host_no_response','host_launch_refused'].includes(String(saga.last_reason))
      ?json({failed:true,duplicate:true,session_id:saga.session_id,reason:saga.last_reason}):json({stopped:true,duplicate:true});
    if(launchTimedOut&&(!['staged','offered','claimed','admitted'].includes(saga.state)||saga.native_id!==null||body.native_id!==null||body.launch_failed!==true))return error('invalid_launch_timeout_receipt',409);
    if(launchRefused&&(!reaped||!['offered','claimed','admitted'].includes(saga.state)||saga.native_id!==null||body.native_id!==null||body.launch_failed!==true
      ||typeof body.failure_reason!=='string'||!/^[a-z_]{1,80}$/.test(body.failure_reason)))return error('invalid_launch_refusal_receipt',409);
    if(!['staged','offered','claimed','admitted','running'].includes(saga.state)&&!pendingRetryStop)return error('session_not_active',409);
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',saga.intake_id);
    if(!intake||intake.session_id!==saga.session_id||intake.assigned_machine_id!==saga.machine_id)return error('stopped_intake_binding_mismatch',409);
    const now=Date.now(),eventKey=`stopped:${saga.attempt_operation_id}:${saga.epoch}`;
    const hostGateRefusal=launchRefused&&body.failure_reason==='host_gh_auth_unavailable';
    if (launchRefused && body.failure_reason === 'disk_below_floor') {
      const nextAttempt = saga.attempt + 1;
      const retryAt = now + 30_000;
      const backpressured = this.transaction(() => {
        const current = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', saga.operation_id);
        if (!current || current.state !== saga.state || current.attempt_operation_id !== saga.attempt_operation_id || current.epoch !== saga.epoch) return false;
        if (!['offered', 'claimed', 'admitted'].includes(current.state)) return false;
        this.db.run(
          "UPDATE dispatch_sagas SET state='pending_machine', attempt=?, attempt_operation_id=?, next_action_at=?, last_reason='disk_below_floor', updated_at=? WHERE operation_id=? AND state=? AND attempt_operation_id=? AND epoch=?",
          nextAttempt, `${saga.operation_id}:${nextAttempt}`, retryAt, now, saga.operation_id, saga.state, saga.attempt_operation_id, saga.epoch,
        );
        this.db.run("UPDATE intakes SET status='queued', updated_at=? WHERE id=? AND session_id=?", now, intake.id, saga.session_id);
        this.appendEvent(intake.id, `backpressure:${saga.attempt_operation_id}:${saga.epoch}`, `machine:${saga.machine_id}`, 'session_launch_backpressure',
          { session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch, reason: 'disk_below_floor', retry_at: retryAt }, now);
        return true;
      });
      if (!backpressured) return error('stale_stopped_receipt', 409);
      await this.scheduleNext();
      return json({ queued: true, backpressure: true, reason: 'disk_below_floor', session_id: saga.session_id, retry_at: retryAt });
    }
    const applied=this.transaction(()=>{
      const current=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
      if(!current||current.state!==saga.state||current.attempt_operation_id!==saga.attempt_operation_id||current.epoch!==saga.epoch)return false;
      if(!['staged','offered','claimed','admitted','running'].includes(current.state)&&!pendingRetryStop)return false;
      this.db.run("UPDATE dispatch_sagas SET state='complete',native_id=COALESCE(native_id,?),next_action_at=NULL,last_reason=?,updated_at=? WHERE operation_id=? AND state=? AND attempt_operation_id=? AND epoch=?",
        typeof body.native_id==='string'?body.native_id:null,String(body.reason),now,saga.operation_id,saga.state,saga.attempt_operation_id,saga.epoch);
      // Intake 7051a7c4: a host release whose GitHub gate refuses every managed
      // start (host_gh_auth_unavailable) must not terminally fail controlled
      // intakes either: like finishInternal, leave them uncontrolled so the
      // failed-intake retry pass re-queues them with backoff instead of
      // parking completion.controlled=1 in failed/launch_failed.
      let status='failed',completion:CompletionRecord|undefined;
      const standingRole=this.isStandingRoleSaga(current);
      if(this.completionControlled(current)&&!hostGateRefusal){
        const verifier=(this.parse(current.routing_json) as JsonRecord|null)?.acceptance_verification===true;
        if(verifier){
          completion=this.verificationOutcome(intake,current,launchFailed?undefined:this.findVerificationVerdict(intake,current),'session_'+String(body.reason),now);
          status=completion.outcome==='claimed'?'accepted':'failed';
        }else{
          const claim=launchFailed?undefined:this.findCompletionClaim(intake,saga);
          if(claim)status='completed-awaiting-review';
          const launchFailureDetail=launchRefused&&typeof body.failure_reason==='string'
            ?`${body.failure_reason}${typeof body.detail==='string'&&body.detail.trim()?`: ${body.detail.trim()}`:''}`:undefined;
          const automated=current.state==='running'&&body.reason==='stop_confirmed'&&body.watchdog_stop===true;
          const ended=!launchFailed&&!lost&&current.state==='running'&&(automated||body.reason!=='stop_confirmed');
          completion=this.completionOutcome(intake,saga,claim,launchFailed?'launch_failed':automated?NO_PROGRESS_REASON:'session_'+String(body.reason),
            !launchFailed&&!lost&&['dead','idle'].includes(String(body.reason)),true,now,
            launchRefused&&typeof body.failure_reason==='string'?{failureReason:body.failure_reason,detail:launchFailureDetail}:timeoutCause,undefined,ended);
        }
      }
      this.db.run("UPDATE intakes SET status=?,final_evidence_json=?,updated_at=? WHERE id=?",status,
        JSON.stringify({...(launchFailed?{launch_failed:true,native_id_absent:true}:lost?{lost:true,inventory_observed_at:body.inventory_observed_at,...(nativeAbsent?{native_outcome:'unconfirmed',native_inventory_absence:body.native_inventory_absence}:{})}:{stopped:true}),...(launchRefused?{failure_reason:body.failure_reason}:timeoutCause?{host_report_reason:timeoutCause.failureReason}:{}),reaped:nativeAbsent?false:reaped,
          operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
          session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,reason:body.reason,
          native_id:body.native_id??null,observed_at:body.observed_at,...(completion?{completion}:standingRole&&status==='failed'?{standing_role_down:this.standingRoleDownMarker(saga.session_id,launchFailed?'launch_failed':'session_'+String(body.reason),now)}:{...(status==='failed'?{auto_retry:this.failedRetryMarker(intake.id,now)}:{})})}),now,intake.id);
      if(hostGateRefusal)this.engineUnhealthyAlert(intake.id,saga,'host_gh_auth_unavailable',now);
      this.appendEvent(intake.id,eventKey,`machine:${saga.machine_id}`,launchFailed?'session_launch_failed':lost?'session_lost':reaped?'session_reaped':'session_stopped',
        {session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,reason:body.reason,native_id:body.native_id??null,
          ...(launchRefused?{failure_reason:body.failure_reason}:timeoutCause?{failure_reason:timeoutCause.failureReason,...(timeoutCause.detail?{detail:timeoutCause.detail}:{})}:{})},now);
      return true;
    });
    if(!applied)return error('stale_stopped_receipt',409);
    if (lost) {
      await this.scheduleNext();
      if (!await this.releaseLostCapacity(saga)) return error('session_cap_release_pending',503);
      return json({lost:true,session_id:saga.session_id,reason:body.reason});
    }
    await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:saga.operation_id,session_id:saga.session_id}),
    }).catch(()=>undefined);
    await this.scheduleNext();
    return launchFailed?json({failed:true,reaped,session_id:saga.session_id,reason:body.reason,
      ...(launchRefused?{failure_reason:body.failure_reason}:{})}):json({stopped:true,reaped,session_id:saga.session_id});
  }


  private async releaseLostCapacity(saga: SagaRow): Promise<boolean> {
    try {
      const response = await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:saga.operation_id,session_id:saga.session_id}),
      });
      return response.ok;
    } catch {
      return false;
    }
  }

  private async authFallbackInternal(request:Request):Promise<Response>{
    const prepared=await this.serializeRouting(()=>this.prepareAuthFallback(request));
    if(prepared instanceof Response)return prepared;
    await this.scheduleNext();
    await this.dispatchSaga(prepared.operation_id);
    await this.scheduleNext();
    return json({fallback:true,session_id:prepared.session_id,engine:prepared.engine,model:prepared.model});
  }

  private async prepareAuthFallback(request:Request):Promise<Response|{operation_id:string;session_id:string;engine:string;model:string}>{
    const body=await bodyObject(request,4096);
    if(typeof body.operation_id!=='string'||typeof body.attempt_operation_id!=='string'||typeof body.session_id!=='string'
      ||typeof body.machine_id!=='string'||!Number.isSafeInteger(body.epoch)||typeof body.reason!=='string')return error('invalid_auth_fallback',400);
    const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',body.operation_id);
    if(!saga||saga.session_id!==body.session_id||saga.machine_id!==body.machine_id||saga.attempt_operation_id!==body.attempt_operation_id
      ||saga.epoch!==body.epoch||!['offered','claimed'].includes(saga.state)||saga.native_id)return error('stale_auth_fallback',409);
    const route=this.parse(saga.routing_json) as (PickedRoute&{attempted_policy_ids?:string[];picker?:unknown;initial_picker?:unknown})|null;
    const tried=[...new Set([...(route?.attempted_policy_ids||[]),route?.policy_id].filter((id):id is string=>typeof id==='string'))];
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',saga.intake_id);
    if(!intake||intake.session_id!==saga.session_id||intake.assigned_machine_id!==saga.machine_id)return error('fallback_intake_binding_mismatch',409);
    const fail=async(reason:string):Promise<Response>=>{
      const now=Date.now();
      const applied=this.transaction(()=>{
        if(!this.fallbackCurrent(saga,intake))return false;
        this.db.run("UPDATE dispatch_sagas SET state='complete',next_action_at=NULL,last_reason=?,updated_at=? WHERE operation_id=? AND state=? AND attempt_operation_id=? AND epoch=? AND native_id IS NULL",
          reason,now,saga.operation_id,saga.state,saga.attempt_operation_id,saga.epoch);
        const row=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=? AND session_id=?',intake.id,saga.session_id);
        const completion=row&&this.completionControlled(saga)?this.completionOutcome(row,saga,undefined,'auth_failed',false,true,now):undefined;
        this.db.run("UPDATE intakes SET status='failed',final_evidence_json=?,updated_at=? WHERE id=? AND session_id=?",
          JSON.stringify({error:'provider_auth_failed',reason,attempted_policy_ids:tried,...(completion?{completion}:{})}),now,intake.id,saga.session_id);
        this.appendEvent(intake.id,`auth-fallback-exhausted:${saga.attempt_operation_id}:${saga.epoch}`,'hub2-dispatch','model_routes_auth_failed',
          {session_id:saga.session_id,attempted_policy_ids:tried,reason},now);
        return true;
      });
      if(!applied)return error('stale_auth_fallback',409);
      await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:saga.operation_id,session_id:saga.session_id}),
      }).catch(()=>undefined);
      console.error('[hub2] MODEL_ROUTE_AUTH_FAILED',JSON.stringify({session_id:saga.session_id,attempted_policy_ids:tried,reason}));
      await this.scheduleNext();
      return json({fallback:false,reason:'all_model_routes_auth_failed'});
    };
    if((this.parse(saga.launch_spec_json) as JsonRecord)?.managed_credential_label!==undefined)
      return await fail('managed_credential_auth_failed');
    if(saga.attempt>=1)return await fail('model_attempts_exhausted');
    if(!route||route.override_reason!==null)return await fail('explicit_route_auth_failed');
    const constraintAncestors=await this.remoteModelAncestors(intake.id);
    const modelConstraints=this.modelConstraintSnapshot(intake.id,constraintAncestors);
    let next:PickedRoute;
    let diagnostics:PickDiagnostics;
    try{
      const launch=this.parse(saga.launch_spec_json) as JsonRecord;
      const picked=await pickCommittedModelRoute(this.env,{interactive:launch.interactive===true,
        ...(launch.start_canary===true ? { start_canary: true } : {}),
        ...(modelConstraints.length?{model_constraints:modelConstraints.map(row=>row.constraint)}:{}),
        ...(typeof launch.workspace==='string'?{workspace:launch.workspace}:{}),
        ...(typeof launch.repository_clone_url==='string'?{repository_clone_url:launch.repository_clone_url}:{}),
        purpose: sessionPurpose(launch.purpose),
        with_goal:launch.with_goal===true,required_capabilities:route.required_capabilities,exclude_policy_ids:tried},
        {project_id:intake.project,operation_id:saga.operation_id,attempt:1,previous_picker:route.picker});
      next=picked.route;diagnostics=picked.diagnostics;
    }catch(caught){
      if(caught instanceof HttpError&&(caught.code==='model_policy_unavailable'||caught.code==='engine_auth_expired'||caught.code==='model_quota_exhausted'))return await fail('all_model_routes_auth_failed');
      if(caught instanceof HttpError)return error(caught.code,caught.status);
      return error('model_picker_data_unavailable',503);
    }
    const launch=this.parse(saga.launch_spec_json) as JsonRecord,nextAttempt=saga.attempt+1,now=Date.now();
    const launchSpec:JsonRecord={...launch,engine:next.engine,model:next.model,...(next.effort?{effort:next.effort}:{})};
    if(!next.effort)delete launchSpec.effort;
    const picker=buildStartPickerEvidence(next,diagnostics,1,route.picker);
    const routeState={...next,...(modelConstraints.length?{model_constraint_sources:modelConstraints}:{}),attempted_policy_ids:[...tried,next.policy_id],picker,
      initial_picker:normalizeStartPickerEvidence(route.initial_picker)??normalizeStartPickerEvidence(route.picker),
      ...((route as JsonRecord).completion_contract===true?{completion_contract:true}:{}),
      ...((route as JsonRecord).completion_contract_omitted==='launch_budget'?{completion_contract_omitted:'launch_budget'}:{})};
    const applied=this.transaction(()=>{
      if(!this.fallbackCurrent(saga,intake))return false;
      if(JSON.stringify(this.modelConstraintSnapshot(intake.id,constraintAncestors))!==JSON.stringify(modelConstraints))return false;
      this.db.run(`UPDATE dispatch_sagas SET state='pending_machine',attempt=?,attempt_operation_id=?,machine_id=?,account_id=?,
        launch_spec_json=?,routing_json=?,next_action_at=?,last_reason='provider_auth_fallback',updated_at=?
        WHERE operation_id=? AND state=? AND attempt_operation_id=? AND epoch=? AND native_id IS NULL`,
        nextAttempt,`${saga.operation_id}:${nextAttempt}`,next.machine_id,next.account_id,JSON.stringify(launchSpec),JSON.stringify(routeState),now,now,
        saga.operation_id,saga.state,saga.attempt_operation_id,saga.epoch);
      this.db.run('UPDATE intakes SET assigned_machine_id=?,updated_at=? WHERE id=? AND session_id=? AND assigned_machine_id=?',
        next.machine_id,now,intake.id,saga.session_id,saga.machine_id);
      this.appendEvent(intake.id,`auth-fallback:${saga.attempt_operation_id}:${saga.epoch}`,'hub2-dispatch','model_route_auth_fallback',
        {session_id:saga.session_id,failed_policy_id:route.policy_id,next_policy_id:next.policy_id,engine:next.engine,model:next.model},now);
      return true;
    });
    if(!applied)return error('stale_auth_fallback',409);
    return {operation_id:saga.operation_id,session_id:saga.session_id,engine:next.engine,model:next.model};
  }

  private fallbackCurrent(saga:SagaRow,intake:IntakeRow):boolean{
    // The actual picker awaits namespace reads. A claim/stop may commit during
    // that await; fence the receipt and intake again inside the write transaction.
    // No await separates this check from UPDATE, so its predicates remain true
    // until commit. MeteredDb.run's cumulative billing counters are not a CAS API.
    const current=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
    const assigned=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intake.id);
    return !!current&&current.state===saga.state&&current.epoch===saga.epoch
      &&current.attempt_operation_id===saga.attempt_operation_id&&current.machine_id===saga.machine_id
      &&current.session_id===saga.session_id&&current.native_id===null&&!!assigned
      &&assigned.session_id===saga.session_id&&assigned.assigned_machine_id===saga.machine_id;
  }

  private async admissionInternal(request: Request): Promise<Response> {
    const body = await bodyObject(request, 4096);
    if (typeof body.operation_id !== 'string' || typeof body.session_id !== 'string'
      || typeof body.machine_id !== 'string' || !Number.isSafeInteger(body.epoch)) return error('invalid_admission', 400);
    const saga = this.sagaByAttempt(String(body.operation_id));
    if (!saga || saga.session_id !== body.session_id || saga.machine_id !== body.machine_id || saga.epoch !== body.epoch
      || !['offered', 'claimed', 'admitted', 'running'].includes(saga.state)) return error('stale_or_unoffered_admission', 409);
    const launch = this.parse(saga.launch_spec_json) as JsonRecord;
    const now = Date.now();
    // Only the current saga binding gates launch; quota and credential health
    // are handled by the model picker and host authentication path.
    const stillCurrent = this.transaction(() => {
      const current = this.sagaByAttempt(saga.attempt_operation_id);
      if (!current || current.operation_id !== saga.operation_id || current.session_id !== saga.session_id
        || current.machine_id !== saga.machine_id || current.epoch !== saga.epoch
        || !['offered', 'claimed', 'admitted', 'running'].includes(current.state)) return false;
      const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', current.intake_id);
      if (!intake || intake.session_id !== current.session_id || intake.assigned_machine_id !== current.machine_id) return false;
      if (current.state === 'running') return intake.status === 'running';
      if (!['offered', 'claimed', 'admitted'].includes(current.state) || intake.status !== 'queued') return false;
      if (current.state !== 'admitted') this.db.run("UPDATE dispatch_sagas SET state='admitted', next_action_at=NULL, updated_at=? WHERE operation_id=? AND state=? AND attempt_operation_id=? AND epoch=?",
        now, current.operation_id, current.state, current.attempt_operation_id, current.epoch);
      const admitted = this.sagaByAttempt(saga.attempt_operation_id);
      const queued = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', current.intake_id);
      return admitted?.operation_id === saga.operation_id && admitted.state === 'admitted'
        && admitted.session_id === saga.session_id && admitted.machine_id === saga.machine_id && admitted.epoch === saga.epoch
        && queued?.session_id === saga.session_id && queued.assigned_machine_id === saga.machine_id && queued.status === 'queued';
    });
    if (!stillCurrent) return error('stale_or_unoffered_admission', 409);
    return json({ launch_allowed: true, epoch: saga.epoch, engine: launch.engine, model: launch.model ?? null, observed_at: now });
  }

  /** Intake 36f9e4b5: attach an already-running aplexer session to an open
   * intake. The saga is born `running` with the normal completion contract, so
   * the existing end-of-session verifier and progress watchdog track it exactly
   * like a Hub-launched session. Nothing is started, stopped or written to the
   * native process. */
  private async registerSessionInternal(request: Request): Promise<Response> {
    const actor = actorFrom(request);
    if (actor?.kind !== 'operator' || !hasScope(actor, 'operator:admin')) return error('forbidden', 403);
    const body = await bodyObject(request, 4096);
    if (Object.keys(body).some(k => !['key', 'machine_id', 'selector', 'intake_task_id'].includes(k))
      || typeof body.key !== 'string' || typeof body.machine_id !== 'string' || typeof body.selector !== 'string'
      || typeof body.intake_task_id !== 'string') return error('invalid_registration', 400);
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', body.intake_task_id);
    if (!intake) return error('unknown_intake_task', 404);
    const hash = await sha256Hex(JSON.stringify(['hub2-register-session-v1', intake.project, intake.id, body.key]));
    const operationId = `${hash.slice(0, 8)}-${hash.slice(8, 12)}-5${hash.slice(13, 16)}-a${hash.slice(17, 20)}-${hash.slice(20, 32)}`;
    const sessionId = `${hash.slice(32, 40)}-${hash.slice(40, 44)}-5${hash.slice(45, 48)}-a${hash.slice(49, 52)}-${hash.slice(52, 64)}`;
    const digest = await sha256Hex(JSON.stringify([operationId, body.machine_id, body.selector, intake.id]));
    const view = (saga: SagaRow, duplicate: boolean) => json({ registered: true, duplicate, session: {
      id: saga.session_id, intake_id: saga.intake_id, machine_id: saga.machine_id, native_id: saga.native_id, state: saga.state, epoch: saga.epoch,
      provenance: 'registered', externally_launched: true }, tracking: { verifier: 'end_of_session', watchdog: 'progress_observe_only' } }, duplicate ? 200 : 201);
    const existing = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId);
    if (existing) return existing.request_digest === digest ? view(existing, true) : error('idempotency_conflict', 409);
    const busy = () => !!this.db.one("SELECT 1 FROM dispatch_sagas WHERE intake_id=? AND state<>'complete'", intake.id);
    if (intake.status !== 'open' || intake.session_id !== null || busy())
      return error('intake_already_assigned', 409, `intake is ${intake.status}${intake.session_id ? ` with session ${intake.session_id}` : ''}; register only into an open intake with no active session`);
    const criteria = this.parse(intake.acceptance_criteria_json);
    if (!Array.isArray(criteria) || criteria.length < 1) return error('acceptance_criteria_required', 409);
    const participants = [intake.owner_actor_id, intake.assigned_actor_id, actor.id].filter((v): v is string => !!v);
    if (!await this.registerControlRoute('session', sessionId, body.machine_id, intake.project, participants, intake.id)) return error('session_route_registration_pending', 503);
    const machine = this.env.MACHINES.get(this.env.MACHINES.idFromName(body.machine_id));
    const bound = await machine.fetch('https://machine.internal/_internal/register-native', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ operation_id: operationId, session_id: sessionId, project_id: intake.project, intake_id: intake.id, machine_id: body.machine_id,
        selector: body.selector, title: intake.title, acceptance_criteria: criteria, registered_by: actor.id }),
    });
    const machineBody = await bound.json().catch(() => ({})) as JsonRecord;
    if (!bound.ok) return error(typeof machineBody.error === 'string' ? machineBody.error : 'registration_failed', bound.status === 404 || bound.status === 409 || bound.status === 503 ? bound.status : 502);
    const launch = machineBody.launch as JsonRecord, epoch = Number(machineBody.epoch), nativeId = String(machineBody.native_id);
    const attempt = `${operationId}:0`;
    const committed = this.transaction(() => {
      const current = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intake.id);
      if (!current || current.status !== 'open' || current.session_id !== null || busy()) return false;
      const now = Date.now(), at = Math.max(now, current.updated_at + 1);
      const spec = Object.fromEntries(Object.entries(launch).filter(([k]) => !k.startsWith('_hub_')));
      this.db.run(`INSERT INTO dispatch_sagas(operation_id, request_digest, request_key, intake_id, session_id, machine_id, account_id, attempt_operation_id, launch_spec_json, routing_json, native_id, route_registered, epoch, state, attempt, next_action_at, last_reason, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 1, ?, 'running', 0, NULL, NULL, ?, ?)`,
        operationId, digest, 'register:' + body.key, intake.id, sessionId, body.machine_id, attempt, JSON.stringify(spec),
        JSON.stringify({ completion_contract: true, registered: true, externally_launched: true }), nativeId, epoch, now, now);
      this.db.run("UPDATE intakes SET status='running', assigned_machine_id=?, assigned_actor_id=?, session_id=?, final_evidence_json=NULL, updated_at=? WHERE id=?",
        body.machine_id, actor.id, sessionId, at, intake.id);
      this.appendEvent(intake.id, `start:${operationId}:requested`, actor.id, 'session_start_requested',
        { operation_id: operationId, session_id: sessionId, machine_id: body.machine_id, registered: true, externally_launched: true }, at);
      this.appendEvent(intake.id, `started:${attempt}:${epoch}`, `machine:${body.machine_id}`, 'native_session_started',
        { session_id: sessionId, machine_id: body.machine_id, epoch, native_id: nativeId, registered: true }, at);
      this.appendEvent(intake.id, `registered:${operationId}`, actor.id, 'session_registered',
        { session_id: sessionId, machine_id: body.machine_id, native_id: nativeId, native_tag: launch.registered_tag ?? null, workspace: launch.workspace ?? null,
          engine: launch.engine ?? null, selector: body.selector, registered_by: actor.id, externally_launched: true,
          tracking: { verifier: 'end_of_session', watchdog: 'progress_observe_only' } }, at);
      return true;
    });
    if (!committed) {
      await machine.fetch('https://machine.internal/_internal/register-native-cancel', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId, operation_id: operationId }) }).catch(() => undefined);
      return error('intake_already_assigned', 409);
    }
    await this.scheduleNext();
    return view(this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', operationId)!, false);
  }

  private async startedInternal(request: Request): Promise<Response> {
    const body = await bodyObject(request, 8192);
    if (typeof body.operation_id !== 'string' || typeof body.attempt_operation_id !== 'string'
      || typeof body.session_id !== 'string' || typeof body.machine_id !== 'string'
      || typeof body.native_id !== 'string' || body.native_id.length<8 || body.native_id.length>128
      || !Number.isSafeInteger(body.epoch)) return error('invalid_started_receipt', 400);
    const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?', body.operation_id);
    if (!saga || saga.session_id !== body.session_id || saga.machine_id !== body.machine_id
      || saga.attempt_operation_id !== body.attempt_operation_id || saga.epoch !== body.epoch) return error('stale_started_receipt', 409);
    const binding=this.workspaceBinding(saga,body.workspace_binding);
    if (saga.state==='complete' && ['host_inventory_stale','native_inventory_absent'].includes(String(saga.last_reason)) && saga.native_id===body.native_id) {
      return json({started:false,lost:true,duplicate:true});
    }
    if (!/^[0-9a-f-]{36}$/i.test(body.native_id)) return error('invalid_started_receipt',400);
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', saga.intake_id);
    if (!intake || intake.session_id !== saga.session_id || intake.assigned_machine_id !== saga.machine_id) return error('started_intake_binding_mismatch', 409);
    if (saga.state === 'running') {
      if(saga.native_id!==body.native_id||intake.status!=='running')return error('native_identity_conflict',409);
      this.transaction(()=>this.pinWorkspaceBinding(saga,binding));
      return json({ started: true, duplicate: true });
    }
    if (saga.state !== 'admitted' || intake.status !== 'queued') return error('session_not_admitted', 409);
    const now = Date.now();
    this.transaction(() => {
      this.pinWorkspaceBinding(saga,binding);
      this.db.run("UPDATE dispatch_sagas SET state='running', native_id=?, updated_at=? WHERE operation_id=? AND state='admitted' AND attempt_operation_id=? AND epoch=?",
        body.native_id, now, saga.operation_id, saga.attempt_operation_id, saga.epoch);
      this.db.run("UPDATE intakes SET status='running', updated_at=? WHERE id=? AND session_id=? AND assigned_machine_id=? AND status='queued'",
        now, intake.id, saga.session_id, saga.machine_id);
      this.appendEvent(intake.id, `started:${saga.attempt_operation_id}:${saga.epoch}`, `machine:${saga.machine_id}`, 'native_session_started',
        { session_id: saga.session_id, machine_id: saga.machine_id, epoch: saga.epoch, native_id: body.native_id }, now);
    });
    await this.resolveIntakeAttention(intake.id, 'later_session_running', saga.session_id);
    return json({ started: true, session_id: saga.session_id, state: 'running' }, 201);
  }

  /** Best-effort AC2 auto-resolve: attention items of an intake's terminal sessions leave needs_attention when
   * the intake closes or a later session on it is running. Never blocks or fails the triggering transition. */
  private async resolveIntakeAttention(intakeId: string, reason: 'intake_closed' | 'later_session_running', exceptSessionId?: string): Promise<void> {
    try {
      const machines = this.db.all<{machine_id: string}>('SELECT DISTINCT machine_id FROM dispatch_sagas WHERE intake_id=?', intakeId);
      for (const {machine_id} of machines) {
        // Bounded retry: a failed cross-machine request must not leave the item stale until some later start.
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            const response = await this.env.MACHINES.get(this.env.MACHINES.idFromName(machine_id)).fetch('https://machine.internal/_internal/resolve-attention', {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({intake_id: intakeId, reason, ...(exceptSessionId ? {except_session_id: exceptSessionId} : {})})});
            if (response.ok) break;
          } catch { /* retry */ }
        }
      }
    } catch (caught) { console.error('[hub2] attention auto-resolve failed', intakeId, caught instanceof Error ? caught.message : ''); }
  }

  private async finishInternal(request: Request): Promise<Response> {
    const body = await bodyObject(request, 16_384);
    if (typeof body.operation_id !== 'string' || typeof body.attempt_operation_id !== 'string' || typeof body.session_id !== 'string'
      || typeof body.machine_id !== 'string' || typeof body.native_id !== 'string' || !Number.isSafeInteger(body.epoch)
      || !Number.isInteger(body.exit_code) || Number(body.exit_code) < -2147483648 || Number(body.exit_code) > 2147483647
      || body.native_exit_confirmed !== true) return error('invalid_completion', 400);
    if(body.launch_failed!==undefined&&typeof body.launch_failed!=='boolean')return error('invalid_completion',400);
    const launchFailed=body.launch_failed===true;
    if(body.stop_requested!==undefined&&typeof body.stop_requested!=='boolean')return error('invalid_completion',400);
    const stopRequested=body.stop_requested===true;
    if(body.late_lost!==undefined&&(body.late_lost!==true||stopRequested||launchFailed))
      return error('invalid_late_loss_finish',400);
    const lateLost=body.late_lost===true;
    const saga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id = ?', body.operation_id);
    const failureEvent=launchFailed&&saga?.state==='complete'&&saga.native_id===null
      ? this.db.one<{kind:string;body_json:string}>('SELECT kind,body_json FROM intake_events WHERE task_id=? AND event_key=?',
        saga.intake_id,`stopped:${saga.attempt_operation_id}:${saga.epoch}`)
        || this.db.one<{kind:string;body_json:string}>('SELECT kind,body_json FROM intake_events WHERE task_id=? AND event_key=?',
          saga.intake_id,`legacy-unobserved:${saga.attempt_operation_id}:${saga.epoch}`) : undefined;
    const failureReason=failureEvent ? (this.parse(failureEvent.body_json) as JsonRecord).reason : undefined;
    const lateLaunchFailure=failureEvent?.kind==='session_launch_failed'
      &&['launch_timeout_no_native','host_no_response','host_launch_refused','legacy_launch_unobserved'].includes(String(failureReason));
    if (!saga || saga.session_id !== body.session_id || saga.machine_id !== body.machine_id
      || saga.attempt_operation_id !== body.attempt_operation_id || saga.epoch !== body.epoch
      || (saga.native_id !== body.native_id&&!(launchFailed&&(saga.state==='admitted'||lateLaunchFailure)&&saga.native_id===null&&/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(body.native_id)))) return error('dispatch_not_found', 404);
    const binding=this.workspaceBinding(saga,body.workspace_binding);
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id = ?', saga.intake_id);
    if (!intake) return error('intake_not_found', 404);
    const lostAttempt=(candidate:SagaRow|undefined)=>candidate?.state==='complete'&&candidate.last_reason==='native_inventory_absent'
      &&candidate.attempt_operation_id===saga.attempt_operation_id&&candidate.epoch===saga.epoch&&candidate.native_id===body.native_id;
    const currentLoss=(candidate:IntakeRow|undefined,currentSaga:SagaRow|undefined)=>{
      if(!candidate||candidate.status!=='failed'||candidate.session_id!==saga.session_id||candidate.assigned_machine_id!==saga.machine_id
        ||!lostAttempt(currentSaga)||!this.completionControlled(currentSaga)||candidate.schedule_id)return false;
      const loss=(this.parse(candidate.final_evidence_json??'{}')??{}) as JsonRecord;
      const routing=this.parse(currentSaga!.routing_json??'{}') as JsonRecord;
      return loss.lost===true&&loss.reason==='native_inventory_absent'&&loss.native_id===body.native_id
        &&loss.operation_id===saga.operation_id&&loss.attempt_operation_id===saga.attempt_operation_id&&loss.epoch===saga.epoch
        &&routing.acceptance_verification!==true&&!this.findCompletionClaim(candidate,saga);
    };
    const reconcileLost=lateLost&&lostAttempt(saga);
    const alreadyFinished = saga.state === 'complete'&&!lateLaunchFailure&&!reconcileLost;
    if (!alreadyFinished&&!lateLaunchFailure&&!reconcileLost && ((launchFailed?saga.state!=='admitted':saga.state!=='running')||intake.session_id!==saga.session_id||intake.assigned_machine_id!==saga.machine_id)) return error('dispatch_not_found', 404);
    const evidence = body.evidence && typeof body.evidence === 'object' && !Array.isArray(body.evidence) ? body.evidence as JsonRecord : undefined;
    if (!evidence) return error('native_exit_evidence_required', 400);
    const normalizedExit = evidence.native_exit === undefined ? undefined : nativeReturncode(evidence.native_exit);
    if (evidence.native_exit !== undefined && (normalizedExit === undefined || normalizedExit !== body.exit_code)) return error('native_exit_code_mismatch', 400);
    if(launchFailed||lateLost){
      const identity=evidence.native_identity as JsonRecord|undefined,exit=evidence.native_exit as JsonRecord|undefined,launch=this.parse(saga.launch_spec_json) as JsonRecord;
      if(!['aplexer_status','aplexer_retirement'].includes(String(evidence.source))||evidence.containment_empty!==true
        ||identity?.id!==body.native_id||identity?.tag!=='task-hub2-'+saga.session_id||identity?.workspace!==boundWorkspace(launch,binding)||normalizedExit!==body.exit_code)return error(lateLost?'invalid_late_loss_finish_proof':'invalid_launch_failure_proof',400);
    }
    const completionDigest=await sha256Hex(JSON.stringify({operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:body.native_id,exit_code:body.exit_code,evidence,...(launchFailed?{launch_failed:true}:{}),...(stopRequested?{stop_requested:true}:{}),...(lateLost?{late_lost:true}:{})}));
    // Replay the verdict for this attempt even after a continuation takes ownership.
    const missingResult=()=>!stopRequested&&!launchFailed&&!!this.db.one(
      "SELECT 1 FROM intake_events WHERE task_id=? AND event_key=? AND kind='task_unfinished'",
      intake.id,'completion:'+saga.operation_id);
    const replay=()=>{
      const event=this.db.one<{body_json:string}>('SELECT body_json FROM intake_events WHERE task_id=? AND event_key=?',intake.id,'finish:'+saga.operation_id);
      if(!event||(this.parse(event.body_json) as JsonRecord)?.completion_digest!==completionDigest)throw new HttpError('completion_proof_conflict',409);
    };
    if(reconcileLost&&!currentLoss(intake,saga))return json({ok:true,historical_only:true});
    if(lateLost&&!reconcileLost&&!alreadyFinished)return error('late_loss_finish_without_loss',409);
    if(alreadyFinished){
      replay();
      this.transaction(()=>this.pinWorkspaceBinding(saga,binding));
      await this.releaseSessionCap(saga.operation_id,saga.session_id);
      return json({ok:true,duplicate:true,...(missingResult()?{missing_result:true}:{})});
    }

    const now = Date.now();
    const nativeDeadline = evidence.native_deadline as JsonRecord | undefined;
    const deadlineExceeded = nativeDeadline?.exceeded === true;
    // Typed native cause first: a deadline or memcg-OOM exit is never relabelled
    // as a launch/host failure, whatever else the host's journal recorded.
    const oom = nativeOom(evidence.native_exit);
    // A stop the progress watchdog requested is Hub's own early recovery of a
    // silent session, not an operator stop: it stays continuable and switches route.
    if(body.watchdog_stop!==undefined&&body.watchdog_stop!==true)return error('invalid_completion',400);
    // Only the machine's first-stop check decides: an intake marker never turns
    // an operator/deadline stop into a continuable watchdog stop.
    const watchdogStop=stopRequested&&!launchFailed&&body.watchdog_stop===true;
    const typedExit:string|undefined=watchdogStop?NO_PROGRESS_REASON:stopRequested?undefined:deadlineExceeded?DEADLINE_REASON:oom?OOM_REASON:undefined;
    const finishedStatus = body.exit_code === 0 && !launchFailed && !deadlineExceeded && !oom ? 'completed-awaiting-review' : 'failed';
    // The host names an engine that refused to start on its auth/preflight
    // check; recovery must repick instead of retrying that engine (intake 62ccfa1e).
    const preflight = typeof body.failure_reason === 'string' && ENGINE_PREFLIGHT_FAILURES.has(body.failure_reason)
      ? body.failure_reason : undefined;
    // Intake 7051a7c4: a host release whose GitHub gate refuses every managed
    // start (host_gh_auth_unavailable) must not terminally fail intakes: the
    // intake is re-queued automatically with backoff instead of sitting in
    // failed/launch_failed for a manual restart.
    const hostGateUnavailable = body.failure_reason === 'host_gh_auth_unavailable';
    // Intake 1b3372a2: the engine started but its API answered
    // authentication_failed / 401 (a launch during a credential rotation). Name
    // it instead of native_exit_<n>; the completion loop relaunches the same
    // route after the credential sync without spending a recovery session.
    const authRejected = !preflight && !hostGateUnavailable && !launchFailed && !stopRequested && !deadlineExceeded && !oom
      && body.exit_code !== 0 && engineAuthRejected(evidence);
    const duplicate=this.transaction(() => {
      const currentSaga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
      if(currentSaga?.state==='complete'&&currentSaga.native_id!==null&&(!reconcileLost||!lostAttempt(currentSaga))){replay();return true;}
      const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intake.id);
      if(reconcileLost&&!currentLoss(current,currentSaga))return true;
      this.pinWorkspaceBinding(saga,binding);
      if(lateLaunchFailure){
        if(currentSaga?.state!=='complete'||currentSaga.native_id!==null||currentSaga.attempt_operation_id!==saga.attempt_operation_id||currentSaga.epoch!==saga.epoch)
          throw new HttpError('completion_binding_changed',409);
        this.appendEvent(intake.id, `finish:${saga.operation_id}`, 'hub2-host', 'finish_evidence_received',
          {session_id:saga.session_id,native_id:body.native_id,exit_code:body.exit_code,evidence,completion_digest:completionDigest,launch_failed:true},now);
        this.db.run('UPDATE dispatch_sagas SET native_id=?,updated_at=? WHERE operation_id=?',body.native_id,now,saga.operation_id);
        if(current?.status==='failed'&&current.session_id===saga.session_id&&current.assigned_machine_id===saga.machine_id){
          const previous=this.parse(current.final_evidence_json??'{}') as JsonRecord;
          this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',
            JSON.stringify({...previous,...stripCompletion(evidence),native_id:body.native_id,exit_code:body.exit_code,native_exit_confirmed:true,
              ...(previous.native_outcome==='unconfirmed'?{native_outcome:'exit_confirmed'}:{}),launch_failed:true,native_id_absent:false}),now,intake.id);
        }
        return false;
      }
      if(!current||(!reconcileLost&&((launchFailed?currentSaga?.state!=='admitted':currentSaga?.state!=='running')||current.session_id!==saga.session_id||current.assigned_machine_id!==saga.machine_id)))throw new HttpError('completion_binding_changed',409);
      // Process exit is not task completion: a controlled session finishes the
      // task only with its own completion claim, whatever the exit code.
      const currentLaunch=currentSaga?this.parse(currentSaga.launch_spec_json) as JsonRecord|null:null;
      const standingRole=this.isStandingRoleSaga(currentSaga);
      const retirementOrStatus=!!currentSaga&&['aplexer_status','aplexer_retirement'].includes(String(evidence.source))
        &&currentLaunch?.engine!=='shell'&&currentLaunch?.start_canary!==true&&!standingRole&&!current.schedule_id;
      if(retirementOrStatus&&currentSaga&&!this.completionControlled(currentSaga)){
        const route=(this.parse(currentSaga.routing_json) as JsonRecord|null)??{};
        currentSaga.routing_json=JSON.stringify({...route,completion_contract:true});
        this.db.run('UPDATE dispatch_sagas SET routing_json=? WHERE operation_id=?',currentSaga.routing_json,saga.operation_id);
      }
      let status:string=standingRole?'failed':finishedStatus,completion:CompletionRecord|undefined;
      const standingExitReason=typedExit??(launchFailed?'launch_failed':stopRequested?'stop_requested'
        :preflight??(authRejected?ENGINE_AUTH_REJECTED_REASON:body.exit_code===0?'exit_without_completion_claim':'native_exit_'+String(body.exit_code)));
      if(currentSaga&&this.completionControlled(currentSaga)&&!hostGateUnavailable){
        const route=(this.parse(currentSaga.routing_json) as JsonRecord|null)??{};
        if(route.acceptance_verification===true){
          const verdict=launchFailed?undefined:this.findVerificationVerdict(current,saga);
          completion=this.verificationOutcome(current,currentSaga,verdict,typedExit??(launchFailed?'launch_failed':stopRequested?'stop_requested'
            :'verifier_exit_'+String(body.exit_code)),now);
          // Hub's own gate decided: independent verification passed and, for
          // code work, the merge gate holds. The intake is accepted.
          status=completion.outcome==='claimed'?'accepted':'failed';
        }else{
          const claim=launchFailed?undefined:this.findCompletionClaim(current,saga);
          status=claim?'completed-awaiting-review':'failed';
          completion=this.completionOutcome(current,saga,claim,standingExitReason,(!launchFailed||typedExit!==undefined)&&(!stopRequested||watchdogStop),true,now,undefined,oom?.detail,retirementOrStatus&&!launchFailed&&(!stopRequested||watchdogStop||deadlineExceeded));
        }
      }else if(!standingRole&&!hostGateUnavailable&&currentLaunch?.start_canary!==true&&status==='completed-awaiting-review'){
        const claim=this.findCompletionClaim(current,saga);
        if(!claim){
          const hasBlocker=!!this.unfinishedCause(current,saga,standingExitReason).blocker;
          const noOutput=currentLaunch?.engine!=='shell'&&this.appendsSinceStart(current,saga).length===0;
          if(hasBlocker||noOutput){
            status='failed';
            completion=this.completionOutcome(current,saga,undefined,standingExitReason,!stopRequested||watchdogStop,true,now,undefined,oom?.detail,false);
          }
        }
      }
      // An uncontrolled failed exit is Hub's own retry candidate: schedule its
      // first (or next, after a Hub retry) bounded attempt with backoff. A
      // host-gate refusal (intake 7051a7c4) is always retryable, even for a
      // controlled session: the engine never started, so there is no
      // completion to judge. Standing-role sessions are restarted by
      // ops-watchdog and get a grace window before alerting instead of Hub
      // auto-retry or immediate recovery_exhausted.
      const retryable=!standingRole&&((status==='failed'&&!completion&&currentLaunch?.start_canary!==true)||(status==='failed'&&hostGateUnavailable&&currentLaunch?.start_canary!==true));
      this.db.run('UPDATE intakes SET status=?, final_evidence_json=?, updated_at=? WHERE id=?', status, JSON.stringify({ ...stripCompletion(evidence), native_id: body.native_id, exit_code: body.exit_code,native_exit_confirmed:true,
        stop_requested:stopRequested,...(launchFailed?{launch_failed:true}:{}),...(preflight?{failure_reason:preflight}:{}),...(!preflight&&hostGateUnavailable?{failure_reason:'host_gh_auth_unavailable'}:{}),...(authRejected?{failure_reason:ENGINE_AUTH_REJECTED_REASON}:{}),...(oom?{failure_reason:OOM_REASON}:{}),...(completion?{completion}:standingRole&&status==='failed'?{standing_role_down:this.standingRoleDownMarker(saga.session_id,standingExitReason,now)}:{...(retryable?{auto_retry:this.failedRetryMarker(intake.id,now)}:{})}) }), now, intake.id);
      if(preflight)this.engineUnhealthyAlert(intake.id,saga,preflight,now);
      else if(hostGateUnavailable)this.engineUnhealthyAlert(intake.id,saga,'host_gh_auth_unavailable',now);
      else if(!launchFailed&&!stopRequested&&!deadlineExceeded&&!oom&&isFastStartRefusal(body.exit_code,saga.created_at,now))
        this.engineUnhealthyAlert(intake.id,saga,'native_exit_'+String(body.exit_code),now);
      this.db.run("UPDATE dispatch_sagas SET state='complete', native_id=?, next_action_at=NULL, last_reason=NULL, updated_at=? WHERE operation_id=?", body.native_id, now, saga.operation_id);
      this.appendEvent(intake.id, `finish:${saga.operation_id}`, 'hub2-host', 'finish_evidence_received', { session_id: saga.session_id, native_id: body.native_id, exit_code: body.exit_code, evidence,completion_digest:completionDigest,...(launchFailed?{launch_failed:true}:{}),...(reconcileLost?{late_lost:true}:{}) }, now);
      if(status==='failed'&&!codeTask(this.parse(current.source_json))){
        const ended=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intake.id);
        if(ended)this.recoverReadOnlyPass(ended,now);
      }
      return false;
    });
    await this.scheduleNext();
    await this.releaseSessionCap(saga.operation_id,saga.session_id);
    if(this.db.one<{status:string}>('SELECT status FROM intakes WHERE id=?',intake.id)?.status==='accepted')await this.resolveIntakeAttention(intake.id,'intake_closed');
    return json({ ok: true, intake_id: intake.id,...(missingResult()?{missing_result:true}:{}),...(duplicate?{duplicate:true}:{}) });
  }

  private async releaseSessionCap(operationId:string,sessionId:string):Promise<void>{
    await this.env.CONTROL.get(this.env.CONTROL.idFromName('global')).fetch('https://control.internal/_internal/session-cap/release',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:operationId,session_id:sessionId}),
    }).catch(()=>undefined);
  }

  private retryableFailure(intake:IntakeRow):boolean{
    if(intake.status!=='failed')return false;
    // Keep the active-session fence, but do not require a special failure proof.
    const prior=intake.session_id?this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=?',intake.session_id):undefined;
    return !prior||prior.state==='complete';
  }

  private isStandingRoleSaga(saga:SagaRow|undefined):boolean{
    if(!saga)return false;
    const launch=this.parse(saga.launch_spec_json) as JsonRecord|null;
    if(isStandingRoleLaunch({interactive:launch?.interactive,key:saga.request_key,reason:launch?.start_reason,standing_role:launch?.standing_role}))return true;
    if(launch?.interactive===true){
      const prior=this.db.one<{request_key:string;launch_spec_json:string}>(
        "SELECT request_key,launch_spec_json FROM dispatch_sagas WHERE intake_id=? AND request_key LIKE 'ops-%' ORDER BY created_at DESC LIMIT 1",
        saga.intake_id);
      if(prior){
        const priorLaunch=this.parse(prior.launch_spec_json) as JsonRecord|null;
        return isStandingRoleLaunch({interactive:priorLaunch?.interactive,key:prior.request_key,reason:priorLaunch?.start_reason,standing_role:priorLaunch?.standing_role});
      }
    }
    return false;
  }

  private standingRoleDownMarker(sessionId:string,reason:string,now:number):JsonRecord{
    return {state:'grace',session_id:sessionId,reason,ended_at:now,alert_at:now+STANDING_ROLE_GRACE_MS};
  }

  private standingRoleGraceNextDeadline():number|undefined{
    return this.db.one<{due:number|null}>(
      `SELECT MIN(CAST(json_extract(final_evidence_json,'$.standing_role_down.alert_at') AS INTEGER)) AS due
       FROM intakes
       WHERE status IN ('failed','open')
         AND json_extract(final_evidence_json,'$.standing_role_down.state')='grace'`)?.due??undefined;
  }

  private runStandingRoleGraceAlerts(now:number):void{
    const rows=this.db.all<IntakeRow>(
      `SELECT * FROM intakes
       WHERE status IN ('failed','open')
         AND json_extract(final_evidence_json,'$.standing_role_down.state')='grace'
         AND CAST(json_extract(final_evidence_json,'$.standing_role_down.alert_at') AS INTEGER)<=?
       ORDER BY updated_at,id LIMIT 16`,now);
    if(!rows.length)return;
    this.transaction(()=>{
      for(const row of rows){
        const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id);
        if(!current||!['failed','open'].includes(current.status))continue;
        const evidence=(this.parse(current.final_evidence_json??'{}') as JsonRecord|null)??{};
        const marker=evidence.standing_role_down as JsonRecord|undefined;
        if(!marker||marker.state!=='grace')continue;
        const alertAt=Number(marker.alert_at);
        if(!Number.isSafeInteger(alertAt)||alertAt>now)continue;
        const sessionId=typeof marker.session_id==='string'?marker.session_id:(current.session_id??'unknown');
        const reason=typeof marker.reason==='string'&&marker.reason?marker.reason:'standing_role_down';
        const endedAt=typeof marker.ended_at==='number'?marker.ended_at:now;
        const downMin=Math.max(1,Math.round((now-endedAt)/60_000));
        this.db.run(
          "UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.standing_role_down.state','alerted','$.standing_role_down.alerted_at',?),updated_at=? WHERE id=?",
          now,now,current.id);
        this.raiseDeveloperAlert(current.id,sessionId,'standing_role_down',reason,0,now,
          {cause:`standing-role session ended (${reason}) and no replacement session started within the ${downMin}-minute grace window`},
          `standing-down:${sessionId}`);
      }
    });
  }

  private completionControlled(saga:SagaRow|undefined):boolean{
    return !!saga&&(this.parse(saga.routing_json) as JsonRecord|null)?.completion_contract===true&&!this.isStandingRoleSaga(saga);
  }

  /** The newest completion claim for exactly this session, written after its
   * start (by the session itself or an operator, enforced at append) and
   * covering every criterion. */
  private findCompletionClaim(intake:IntakeRow,saga:SagaRow):CompletionClaim|undefined{
    const criteria=this.parse(intake.acceptance_criteria_json),count=Array.isArray(criteria)?criteria.length:0;
    const started=this.db.one<{seq:number}>('SELECT seq FROM intake_events WHERE task_id=? AND event_key=?',intake.id,`start:${saga.operation_id}:requested`)?.seq;
    if(started===undefined)return undefined;
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' AND seq>? ORDER BY seq DESC LIMIT 200",intake.id,started)){
      const claim=completionClaim((this.parse(row.body_json) as JsonRecord|null)?.evidence,saga.session_id,count);
      if(claim)return claim;
    }
    return undefined;
  }

  /** The verifier has its own session-bound event and can never reuse the
   * implementation's completion claim as its verdict. */
  private findVerificationVerdict(intake:IntakeRow,saga:SagaRow):VerificationVerdict|undefined{
    const criteria=this.parse(intake.acceptance_criteria_json),count=Array.isArray(criteria)?criteria.length:0;
    const started=this.db.one<{seq:number}>('SELECT seq FROM intake_events WHERE task_id=? AND event_key=?',intake.id,`start:${saga.operation_id}:requested`)?.seq;
    if(started===undefined)return undefined;
    for(const row of this.db.all<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='worker_append' AND seq>? ORDER BY seq DESC LIMIT 200",intake.id,started)){
      const verdict=verificationVerdict((this.parse(row.body_json) as JsonRecord|null)?.evidence,saga.session_id,count);
      if(verdict)return verdict;
    }
    return undefined;
  }

  /** Turn a verifier exit into one durable result: pass, explicit gaps to send
   * back to the worker, a bounded verifier retry, or a loud escalation. */
  private verificationOutcome(intake:IntakeRow,saga:SagaRow,verdict:VerificationVerdict|undefined,exitReason:string,now:number):CompletionRecord{
    const route=(this.parse(saga.routing_json) as JsonRecord|null)??{};
    const attempt=Number(route.verification_attempt),origin=String(route.verification_origin_session_id??'');
    const picker=(route.picker as JsonRecord|undefined)??{};
    const excluded=Array.isArray(route.exclude_policy_ids)?route.exclude_policy_ids.filter((v):v is string=>typeof v==='string'):[];
    if(typeof picker.policy_id==='string'&&!excluded.includes(picker.policy_id))excluded.push(picker.policy_id);
    const previous=String(route.verification_of_session_id??'');
    const priorVerifier=previous&&previous!==origin?previous:undefined;
    const gaps=[...(verdict?.gaps??[])];
    let mergeBlocked=false,passed=verdict?.verdict==='pass',lateGate=false,noCodeWaived=false;
    if(this.gateRequired(intake)){
      if(passed&&verdict?.no_code_changes===true&&this.noCodeChangesWaivesGate(intake)){
        noCodeWaived=true;
      }else{
        const gate=this.intakeMergeGate(intake);
        if(!gate.ok){
          if(passed){
            passed=false;mergeBlocked=true;
            gaps.push(...mergeGaps(gate));
          }else if(verdict&&this.onlyGateGaps(verdict.gaps??[],gate)){
            // A verifier started under the older prompt can report a failed
            // gate as a failed verdict. If every gap is a merge-gate problem,
            // only the gate blocked. Post-finish auto-close releases the
            // intake on fresh satisfying evidence; the verification record
            // carries merge_gate_only.
            mergeBlocked=true;
          }
        }else if(verdict&&verdict.verdict==='fail'&&this.onlyGateGaps(verdict.gaps??[],gate)){
          // Late-evidence race: the verifier failed on a stale red gate, but the
          // gate holds now and no criterion was ever unmet (every gap is a
          // Hub-formatted merge-gate gap). Accept at once (post-finish
          // auto-close) instead of waiting for another evidence POST.
          passed=true;lateGate=true;
        }
      }
    }
    // A pass exists only inside an explicit verdict record: the gate reads the
    // verdict, never the process exit, so a verifier exit without a verdict is
    // retried, then escalated — it can never accept the intake. The journaled
    // reason names its basis (intake 95ded88d: the raw exit label was recorded
    // even on verdict-backed passes, so 'task_acceptance_verified' carried
    // reason 'verifier_exit_without_verdict' and verified work looked
    // auto-accepted). A no-verdict exit 0 keeps that canonical name; the exit
    // label itself is journaled separately as exit_reason.
    const reason=verdict?'verifier_verdict_'+verdict.verdict+(mergeBlocked?'_merge_gate_blocked':'')+(lateGate?'_late_gate':'')
      :exitReason==='verifier_exit_0'?'verifier_exit_without_verdict':exitReason;
    const explicit=verdict!==undefined;
    const round=typeof route.verification_round==='string'?route.verification_round:undefined;
    const criteria=this.parse(intake.acceptance_criteria_json);
    const missing=explicit?undefined:`${reason}: ${verifierNoVerdictCause(this.appendsSinceStart(intake,saga),saga.session_id,Array.isArray(criteria)?criteria.length:0)}`;
    const depth=this.continuationDepth(intake.id);
    const retry=!explicit&&attempt<MAX_VERIFICATION_ATTEMPTS;
    const escalated=!explicit&&!retry;
    const state:VerificationAction['state']=passed?'passed':explicit?'failed':retry?'pending':'escalated';
    const verification:VerificationAction={state,key:'verify:'+origin+(round?':'+round:'')+':'+String(attempt),...(round?{round}:{}),attempts:Number.isSafeInteger(attempt)?attempt:0,
      tries:0,next_action_at:retry?now:null,original_session_id:origin,
      ...(typeof route.verification_summary==='string'&&route.verification_summary?{summary:route.verification_summary}:{}),
      ...(gaps.length?{gaps}:{}),...(priorVerifier?{previous_verifier_session_id:priorVerifier}:{}),
      ...(mergeBlocked?{merge_gate_only:true}:{}),
      excluded_policy_ids:excluded,...(!explicit?{last_reason:reason}:{})};
    const record:CompletionRecord={controlled:true,session_id:saga.session_id,outcome:passed?'claimed':'unfinished',
      reason:passed?'acceptance_verified':explicit?'acceptance_verification_failed':escalated?'verification_exhausted':'verification_incomplete',
      depth,...(typeof route.verification_summary==='string'&&route.verification_summary?{summary:route.verification_summary}:{}),verification,
      ...(!passed&&gaps.length?{cause:'Acceptance gaps: '+gaps.join(' | ')}:missing?{cause:missing}:{})};
    // Keep the worker's failure policy across the intervening verifier, including
    // urgent route changes, deadline renewals and the original diagnostic.
    const ended=explicit&&!passed&&!mergeBlocked&&!round?this.db.one<{reason:string;cause:string|null;blocker:string|null}>(`
      SELECT json_extract(e.body_json,'$.reason') reason,json_extract(e.body_json,'$.cause') cause,
        json_extract(e.body_json,'$.blocker') blocker
      FROM dispatch_sagas s JOIN intake_events e ON e.task_id=s.intake_id AND e.event_key='completion:'||s.operation_id
      WHERE s.intake_id=? AND s.session_id=? AND e.kind='task_unfinished'`,intake.id,origin):undefined;
    if(ended){
      record.reason=ended.reason;
      if(ended.blocker)record.blocker=this.parse(ended.blocker) as TaskBlocker;
      if(ended.cause)record.cause=[record.cause,ended.cause].filter(Boolean).join(' | ');
    }
    const resumeAt=explicit&&!passed&&!mergeBlocked?this.resumeAt(intake,record,now):undefined;
    const hard=record.blocker&&HARD_BLOCKERS.includes(record.blocker.cause);
    if(passed){
      record.delivery={state:'pending',key:'terminal:'+saga.operation_id,tries:0,next_action_at:now};
    }else if(resumeAt!==undefined){
      record.continuation={state:'pending',key:'fix:'+saga.operation_id,tries:0,next_action_at:resumeAt};
    }else if(!retry){
      record.delivery={state:'pending',key:'terminal:'+saga.operation_id,tries:0,next_action_at:now};
      this.raiseDeveloperAlert(intake.id,saga.session_id,mergeBlocked?'merge_gate_blocked':hard?'blocked':record.reason==='completion_contract_omitted_launch_budget'?'not_recoverable':ended?'recovery_exhausted':'verification_exhausted',record.reason,depth,
        now,{cause:record.cause??reason,blocker:record.blocker});
    }
    this.appendEvent(intake.id,'verification-result:'+saga.operation_id,VERIFICATION_ACTOR,
      passed?'task_acceptance_verified':explicit?'task_acceptance_verification_failed':'task_verifier_unfinished',
      {session_id:saga.session_id,original_session_id:origin,attempt,verdict:passed?'pass':explicit?'fail':'missing',reason,exit_reason:exitReason,
        ...(missing?{cause:missing}:{}),...(gaps.length?{gaps}:{}),...(mergeBlocked?{merge_gate_blocked:true}:{}),
        ...(noCodeWaived?{no_code_changes:true}:{}),
        ...(lateGate?{late_gate:true,original_verdict:'fail'}:{})},now);
    return record;
  }

  /** Every gap is a merge-gate problem: either a Hub-formatted 'Merge gate: '
   * line (the only producer is Hub's own mergeGaps), or the text of a problem
   * in the current gate evaluation. Used to recognize the prescribed verifier
   * failure (fail verdict, criteria met, only the gate blocked) without
   * letting free-text criterion gaps release the intake. */
  private onlyGateGaps(gaps:unknown,gate:{ok:boolean;problems:string[]}):boolean{
    if(!Array.isArray(gaps)||!gaps.length)return false;
    const norm=(s:string)=>s.toLowerCase().replace(/\s+/g,' ').trim();
    return gaps.every(g=>{
      if(typeof g!=='string')return false;
      if(g.startsWith('Merge gate: '))return true;
      const n=norm(g);
      if(n.length<8)return false;
      return gate.problems.some(p=>{
        const pn=norm(String(p));
        return pn.length>=8&&(n.includes(pn)||pn.includes(n));
      });
    });
  }

  /** Appends written after this attempt's start by this session's own authenticated
   * actor (`session:<id>`), newest first. Operator or other-session appends are
   * the append API's trusted actor_id, never note text, so a human follow-up is
   * not worker output and cannot mask a terminal failure. */
  private appendRowsSinceStart(intake:IntakeRow,saga:SagaRow):Array<{seq:number;at:number;body:JsonRecord}>{
    const started=this.db.one<{seq:number}>('SELECT seq FROM intake_events WHERE task_id=? AND event_key=?',intake.id,`start:${saga.operation_id}:requested`)?.seq;
    if(started===undefined)return [];
    return this.db.all<{seq:number;at:number;body_json:string}>(
      "SELECT seq,at,body_json FROM intake_events WHERE task_id=? AND kind='worker_append' AND actor_id=? AND seq>? ORDER BY seq DESC LIMIT 200",intake.id,'session:'+saga.session_id,started)
      .map(row=>({seq:row.seq,at:row.at,body:(this.parse(row.body_json) as JsonRecord|null)??{}}));
  }

  private appendsSinceStart(intake:IntakeRow,saga:SagaRow):JsonRecord[]{
    return this.appendRowsSinceStart(intake,saga).map(row=>row.body);
  }

  /** Why this attempt ended unfinished: a current blocker record (not superseded
   * by later progress notes or evidence), else the newest note. */
  private unfinishedCause(intake:IntakeRow,saga:SagaRow,reason:string,hostReport?:string):{cause:string;blocker?:TaskBlocker;blockerEvent?:{seq:number;at:number}}{
    const rows=this.appendRowsSinceStart(intake,saga);
    let blocker:TaskBlocker|undefined,blockerEvent:{seq:number;at:number}|undefined;
    for(const row of rows){
      const current=taskBlocker(row.body.evidence,saga.session_id);
      if(current){blocker=current;blockerEvent={seq:row.seq,at:row.at};break;}
      const hasNote=typeof row.body.note==='string'&&row.body.note.trim().length>0;
      const ev=row.body.evidence;
      const hasProgressEvidence=!!ev&&typeof ev==='object'&&!Array.isArray(ev)&&(ev as JsonRecord).kind!=='task_blocked';
      if(hasNote||hasProgressEvidence)break;
    }
    const note=rows.find(row=>typeof row.body.note==='string'&&row.body.note.trim())?.body.note as string|undefined;
    return {cause:exitCause(reason,blocker,note,hostReport),...(blocker?{blocker}:{}),...(blockerEvent?{blockerEvent}:{})};
  }

  /** Verifier starts never reset worker recovery budgets. Worker starts, newest first, flagged when they relaunched an attempt the
   * engine refused with authentication_failed (intake 1b3372a2). */
  private hubStarts(intakeId:string,limit:number):Array<{actor_id:string;credential:boolean}>{
    return this.db.all<{actor_id:string;override_reason:string|null}>(`SELECT actor_id,json_extract(body_json,'$.routing_decision.override_reason') AS override_reason
      FROM intake_events WHERE task_id=? AND kind='session_start_requested' AND actor_id<>? ORDER BY seq DESC LIMIT ?`,intakeId,VERIFICATION_ACTOR,limit)
      .map(row=>({actor_id:row.actor_id,credential:row.actor_id===COMPLETION_ACTOR&&row.override_reason===CREDENTIAL_RELAUNCH_OVERRIDE}));
  }

  /** Consecutive Hub-started continuations since the last requester start. A
   * credential relaunch is not a recovery session: it neither counts nor ends
   * the run (intake 1b3372a2). */
  private continuationDepth(intakeId:string):number{
    let depth=0;
    for(const row of this.hubStarts(intakeId,(MAX_DEADLINE_CONTINUATIONS+1)*(MAX_CREDENTIAL_RELAUNCHES+1))){
      if(row.credential)continue;
      if(row.actor_id!==COMPLETION_ACTOR)break;
      depth++;
    }
    return depth;
  }

  /** Consecutive credential relaunches since the last other start. */
  private credentialRelaunchDepth(intakeId:string):number{
    let depth=0;
    for(const row of this.hubStarts(intakeId,MAX_CREDENTIAL_RELAUNCHES+1)){
      if(!row.credential)break;
      depth++;
    }
    return depth;
  }

  /** Records the task outcome of a terminal attempt (inside its transaction) and
   * schedules at most one follow-up action: a continuation or a delivery. */
  /** Apply the same worker recovery policy before and after independent review. */
  private resumeAt(intake:IntakeRow,record:CompletionRecord,now:number):number|undefined{
    const {reason,blocker,depth}=record;
    if(reason==='completion_contract_omitted_launch_budget'||(blocker&&HARD_BLOCKERS.includes(blocker.cause)))return;
    // A credential rotation gets its own bounded backoff outside the work budget.
    if(reason===ENGINE_AUTH_REJECTED_REASON){
      const attempts=this.credentialRelaunchDepth(intake.id);
      return attempts<MAX_CREDENTIAL_RELAUNCHES?now+credentialRelaunchDelay(attempts):undefined;
    }
    if(depth>=urgentContinuationLimit(reason,intake.priority))return;
    return blocker?.cause==='waiting'?now+BLOCKED_WAIT_MS:now;
  }

  private completionOutcome(intake:IntakeRow,saga:SagaRow,claim:CompletionClaim|undefined,reason:string,continuable:boolean,deliver:boolean,now:number,launchFailure?:{failureReason:string;detail?:string}, exitDetail?:string,verifyEnd=false):CompletionRecord{
    const depth=this.continuationDepth(intake.id);
    const contractOmitted=(this.parse(saga.routing_json) as JsonRecord|null)?.completion_contract_omitted==='launch_budget';
    const baseUnfinished=claim?undefined:this.unfinishedCause(intake,saga,reason,launchFailure?(launchFailure.detail??launchFailure.failureReason):exitDetail);
    const unfinished=baseUnfinished&&launchFailure?{...baseUnfinished,failureReason:launchFailure.failureReason}:baseUnfinished;
    // Only a session that ended on its own is judged by its blocker; an operator
    // stop, a lost host or a failed launch keeps its own reason and alert policy.
    const blocker=unfinished?.blocker,hard=continuable&&!!blocker&&HARD_BLOCKERS.includes(blocker.cause);
    const record:CompletionRecord={controlled:true,session_id:saga.session_id,outcome:claim?'claimed':'unfinished',
      reason:claim?'completion_claimed':contractOmitted?'completion_contract_omitted_launch_budget':hard?'blocked_'+blocker!.cause:reason,depth,
      ...(claim?.summary?{summary:claim.summary}:{}),...(claim||verifyEnd?{verification:{state:'pending',key:'verify:'+saga.operation_id,attempts:0,tries:0,
        next_action_at:this.operatorStepPending(intake)?null:now,original_session_id:saga.session_id,summary:claim?.summary??("No completion claim. End reason: "+reason),excluded_policy_ids:[]}}:{}),
      ...(unfinished?{cause:unfinished.cause}:{}),...(blocker?{blocker}:{})};
    // P6: a claimed intake with a pending operator step holds verification until
    // the step is done. No continuation is scheduled while waiting.
    const heldStep = record.verification ? this.operatorStepPending(intake) : null;
    if (heldStep) this.queueOperatorStepAlert(intake.id, saga.session_id, heldStep, now);
    const resumeAt=continuable&&!record.verification?this.resumeAt(intake,record,now):undefined;
    if(resumeAt!==undefined)
      record.continuation={state:'pending',key:'continue:'+saga.operation_id,tries:0,next_action_at:resumeAt};
    else if(!record.verification&&deliver)record.delivery={state:'pending',key:'terminal:'+saga.operation_id,tries:0,next_action_at:now};
    // Fail loudly (intake 42b42c9b): a session that ended on its own with no completion
    // claim and nothing appended (no note, evidence or blocker) produced no visible work.
    // Typed alert to the developer even when a continuation follows; owner is not changed.
    const silent=!claim&&(reason==='exit_without_completion_claim'||reason===NO_PROGRESS_REASON||reason.startsWith('native_exit_')||reason.startsWith('session_')&&reason!=='session_stop_confirmed')&&this.appendsSinceStart(intake,saga).length===0;
    if(silent&&(record.continuation||record.verification)){
      const alert={recipient:DEVELOPER_ALERT_RECIPIENT,kind:'session_ended_no_output',reason,session_id:saga.session_id,machine_id:saga.machine_id,
        detail:'Session ended with containment empty, no completion claim and no appended output.'};
      this.appendEvent(intake.id,'developer-alert:session_ended_no_output:'+saga.session_id,COMPLETION_ACTOR,'developer_alert_raised',alert,now);
      console.error('[hub2] SESSION_ENDED_NO_OUTPUT alert='+DEVELOPER_ALERT_RECIPIENT,JSON.stringify({intake_id:intake.id,...alert}));
    }
    // Every unclaimed end Hub does not recover itself (bound spent, lost host,
    // failed launch) gets a developer owner; only an operator stop is exempt.
    if(!record.verification&&!claim&&!record.continuation&&!['stop_requested','session_stop_confirmed'].includes(record.reason))
      this.raiseDeveloperAlert(intake.id,saga.session_id,silent&&!hard?'session_ended_no_output':hard?'blocked':continuable&&!contractOmitted?'recovery_exhausted':'not_recoverable',record.reason,depth,now,unfinished);
    this.appendEvent(intake.id,'completion:'+saga.operation_id,COMPLETION_ACTOR,claim?'task_completion_claimed':'task_unfinished',
      {session_id:saga.session_id,reason:record.reason,depth,next:heldStep?'operator-step-wait':record.continuation?'continue':record.delivery?'deliver':record.verification?'verify':'none',
        ...(heldStep?{operator_step:{kind:heldStep.kind,command:heldStep.command,target:heldStep.target}}:{}),
        ...(unfinished?{cause:unfinished.cause}:{}),...(blocker?{blocker}:{}),
        ...(claim?{criteria_met:claim.met,...(claim.summary?{summary:claim.summary}:{})}:{})},now);
    return record;
  }

  private completionDue(now:number):IntakeRow[]{
    return this.db.all<IntakeRow>(`SELECT i.* FROM intakes i WHERE ${COMPLETION_ELIGIBLE}
      AND (${COMPLETION_DUE})<=? ORDER BY i.updated_at,i.id LIMIT 8`,now-ACCEPTED_COMPLETION_WINDOW_MS,now);
  }

  private completionNextDeadline():number|undefined{
    return this.db.one<{due:number|null}>(`SELECT MIN(${COMPLETION_DUE}) AS due
      FROM intakes i WHERE ${COMPLETION_ELIGIBLE}`,Date.now()-ACCEPTED_COMPLETION_WINDOW_MS)?.due??undefined;
  }

  /** CAS-update the completion record of the attempt that is still current. */
  private saveCompletion(intake:IntakeRow,update:(record:CompletionRecord)=>void,event?:{key:string;kind:string;body:JsonRecord}):boolean{
    return this.transaction(()=>{
      const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intake.id);
      if(!current||current.session_id!==intake.session_id||current.status!==intake.status
        ||current.updated_at!==intake.updated_at||current.final_evidence_json!==intake.final_evidence_json)return false;
      const evidence=this.parse(current.final_evidence_json??'{}') as JsonRecord;
      const record=evidence.completion as CompletionRecord|undefined;
      if(!record||record.controlled!==true||record.session_id!==intake.session_id)return false;
      update(record);
      const now=Math.max(Date.now(),current.updated_at+1);
      this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',JSON.stringify({...evidence,completion:record}),now,current.id);
      if(event)this.appendEvent(current.id,event.key,COMPLETION_ACTOR,event.kind,event.body,now);
      return true;
    });
  }

  /** Bounded, durable follow-up of terminal attempts, driven by the project alarm. */
  private async runCompletionActions(now:number):Promise<void>{
    for(let intake of this.completionDue(now)){
      let record=(this.parse(intake.final_evidence_json??'{}') as JsonRecord).completion as CompletionRecord|undefined;
      if(!record||record.controlled!==true||record.session_id!==intake.session_id
        ||!this.completionControlled(this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=?',record.session_id)))continue;
      if(record.continuation?.state==='pending'&&this.onlyMergeBlocked(intake,record)){
        // A pre-upgrade verdict may still have a continuation queued.
        this.saveCompletion(intake,next=>{
          delete next.continuation;
          next.delivery={state:'pending',key:'terminal:merge-gate:'+next.session_id,tries:0,next_action_at:now};
        });
        continue;
      }
      if(record.continuation?.state==='pending'&&record.continuation.snapshot_seq===undefined){
        const fixed=this.fixContinuationSnapshot(intake);
        if(!fixed)continue;
        ({intake,record}=fixed);
      }
      try{
        if(record.verification?.state==='pending')await this.startVerification(intake,record);
        else if(record.continuation?.state==='pending')await this.continueTask(intake,record);
        else if(record.delivery?.state==='pending')await this.deliverOutcome(intake,record);
      }catch(caught){
        // Never let one record spin the alarm: back off, then give up bounded.
        console.error('[hub2] completion action failed:',caught);
        this.saveCompletion(intake,next=>{
          if(next.verification?.state==='pending'){
            const verification=next.verification;
            verification.tries++;verification.last_reason='internal_error';
            if(verification.tries>=MAX_VERIFICATION_START_TRIES){
              verification.state='escalated';verification.next_action_at=null;
              next.delivery={state:'pending',key:'terminal:'+verification.original_session_id,tries:0,next_action_at:Date.now()};
              this.raiseDeveloperAlert(intake.id,record.session_id,'verification_start_failed','internal_error',record.depth,Date.now());
            }else verification.next_action_at=Date.now()+retryDelay(verification.tries);
            return;
          }
          const action=next.continuation?.state==='pending'?next.continuation:next.delivery;
          if(!action)return;
          action.tries++;action.last_reason='internal_error';
          const limit=action===next.continuation?MAX_CONTINUATION_TRIES:MAX_DELIVERY_TRIES;
          if(action.tries>=limit){
            const continuing=action===next.continuation;
            action.state=continuing?'refused':'failed';action.next_action_at=null;
            if(continuing){
              const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=?',record.session_id);
              next.delivery={state:'pending',key:'terminal:'+(saga?.operation_id??record.session_id),tries:0,next_action_at:Date.now()};
              this.raiseDeveloperAlert(intake.id,record.session_id,'recovery_start_failed','internal_error',record.depth,Date.now(),
                record.cause?{cause:record.cause,...(record.blocker?{blocker:record.blocker}:{})}:undefined);
            }
          }else action.next_action_at=Date.now()+retryDelay(action.tries);
        });
      }
    }
  }

  /** Start a read-only verifier as a normal durable Hub session. The stable
   * idempotency key means a crash after dispatch cannot start a duplicate. */
  private async startVerification(intake:IntakeRow,record:CompletionRecord):Promise<void>{
    // P6: verification never starts while the operator step is pending. The
    // wait spends no continuation: keep the verification pending with no
    // deadline and make sure exactly one alert names the command to run.
    const held = this.operatorStepPending(intake);
    if (held) {
      this.transaction(() => this.queueOperatorStepAlert(intake.id, record.session_id, held, Date.now()));
      this.saveCompletion(intake, next => {
        if (next.verification?.state === 'pending') next.verification.next_action_at = null;
      });
      return;
    }
    const action=record.verification!,origin=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',action.original_session_id,intake.id);
    const previous=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',record.session_id,intake.id);
    if(!origin||!previous||intake.session_id!==record.session_id){
      this.saveCompletion(intake,next=>{
        if(!next.verification)return;
        next.verification.state='escalated';next.verification.next_action_at=null;next.verification.last_reason='verification_origin_missing';
        next.delivery={state:'pending',key:'terminal:'+record.session_id,tries:0,next_action_at:Date.now()};
        this.raiseDeveloperAlert(intake.id,record.session_id,'verification_start_failed','verification_origin_missing',record.depth,Date.now());
      });
      return;
    }
    const attempt=action.attempts+1;
    if(attempt>MAX_VERIFICATION_ATTEMPTS){
      this.saveCompletion(intake,next=>{
        if(!next.verification)return;
        next.verification.state='escalated';next.verification.next_action_at=null;next.verification.last_reason='verification_attempt_limit';
        next.delivery={state:'pending',key:'terminal:'+record.session_id,tries:0,next_action_at:Date.now()};
        this.raiseDeveloperAlert(intake.id,record.session_id,'verification_exhausted','verification_attempt_limit',record.depth,Date.now());
      });
      return;
    }
    const excluded=new Set(action.excluded_policy_ids);
    // A new operator round may retry a repaired verifier from an older
    // round. Always exclude the implementation and every pick in this round.
    for(const saga of action.round&&attempt===1?[origin]:[origin,previous]){
      const route=(this.parse(saga.routing_json) as JsonRecord|null)??{},picker=route.picker as JsonRecord|undefined;
      if(typeof picker?.policy_id==='string')excluded.add(picker.policy_id);
    }
    const key='verify:'+action.original_session_id+(action.round?':'+action.round:'')+':'+attempt;
    const hash=await sha256Hex(JSON.stringify(['hub2-start-session-v1',intake.project,intake.id,key]));
    const verifierSessionId=`${hash.slice(0,8)}-${hash.slice(8,12)}-5${hash.slice(13,16)}-a${hash.slice(17,20)}-${hash.slice(20,32)}`;
    const criteria=this.parse(intake.acceptance_criteria_json);
    const prompt=verificationPrompt(intake.id,verifierSessionId,action.original_session_id,attempt,
      action.summary??record.summary??'',Array.isArray(criteria)?criteria.map(String):[],this.gateRequired(intake));
    const originalLaunch=this.parse(origin.launch_spec_json) as JsonRecord;
    const body:JsonRecord={key,workspace:checkoutWorkspace(originalLaunch,this.workspaceBinding(origin)),prompt,purpose:'review',
      timeout_seconds:1800,verification_of_session_id:record.session_id,verification_origin_session_id:action.original_session_id,
      verification_attempt:attempt,verification_summary:action.summary??record.summary??'',exclude_policy_ids:[...excluded],
      ...(action.round?{verification_round:action.round}:{})};
    body.machine_id=origin.machine_id;
    const actor:Actor={id:VERIFICATION_ACTOR,kind:'agent',resource_id:intake.project,scopes:['session:start','intake:read','project:'+intake.project]};
    let outcome:{state:'started'|'retry'|'refused';reason?:string;detail?:string;session_id?:string};
    try{
      const response=await this.startIntake(new Request('https://project.internal/api/intakes/'+encodeURIComponent(intake.id)+'/start',{
        method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify(body)}),intake.id,originalLaunch);
      const result=await response.json().catch(()=>({})) as JsonRecord;
      const detail=typeof result.detail==='string'&&result.detail.trim()?result.detail.trim():undefined;
      if(response.ok)outcome={state:'started',session_id:String((result.session as JsonRecord|undefined)?.id??verifierSessionId)};
      else outcome={state:response.status>=500||response.status===429?'retry':'refused',reason:String(result.error??response.status),...(detail?{detail}:{})};
    }catch(caught){outcome=caught instanceof HttpError
      ?{state:caught.status>=500||caught.status===429?'retry':'refused',reason:caught.code,...(caught.detail?{detail:caught.detail}:{})}
      :{state:'retry',reason:'verification_start_uncertain'};}
    if(outcome.state==='started'){
      this.transaction(()=>this.appendEvent(intake.id,key,VERIFICATION_ACTOR,'task_verification_started',
        {original_session_id:action.original_session_id,previous_session_id:record.session_id,session_id:outcome.session_id??verifierSessionId,
          attempt,excluded_policy_ids:[...excluded]},Date.now()));
      return;
    }
    // The picker already tries advertised alternatives and compatible hosts.
    // Wait when none remain, preserving both the retry budget and diagnostics.
    const placementBlocked=outcome.reason==='engine_not_advertised'||outcome.reason==='no_connected_host';
    const routeBlocked=outcome.state==='retry'&&(placementBlocked||verifierWaitsOnQuota(outcome.reason));
    const waitEvent=placementBlocked?'task_verification_waiting_on_placement':'task_verification_waiting_on_quota';
    const tries=routeBlocked?action.tries:action.tries+1,exhausted=!routeBlocked&&(outcome.state==='refused'||tries>=MAX_VERIFICATION_START_TRIES);
    const cause=startFailureCause(outcome.reason??'verification_start_failed',outcome.detail);
    const waitStarted=routeBlocked&&action.last_reason!==outcome.reason;
    this.saveCompletion(intake,next=>{
      const verification=next.verification;if(!verification)return;
      verification.tries=tries;verification.last_reason=outcome.reason??'verification_start_failed';verification.last_detail=cause??null;
      if(routeBlocked){
        verification.next_action_at=Date.now()+BLOCKED_WAIT_MS;
        return;
      }
      if(exhausted){
        verification.state='escalated';verification.next_action_at=null;
        next.delivery={state:'pending',key:'terminal:'+record.session_id,tries:0,next_action_at:Date.now()};
        this.raiseDeveloperAlert(intake.id,record.session_id,'verification_start_failed',verification.last_reason,record.depth,Date.now(),cause?{cause}:undefined);
      }else verification.next_action_at=Date.now()+retryDelay(tries);
    },exhausted||waitStarted?{key:key+(routeBlocked?':waiting':':refused'),
      kind:routeBlocked?waitEvent:'task_verification_start_refused',
      body:{session_id:record.session_id,attempt,reason:outcome.reason??null,...(cause?{detail:cause}:{}),tries}}:undefined);
  }

  /** Loud, durable alert to the Hub developer (never the requester's channels)
   * when Hub cannot recover an unfinished intake itself. Runs inside the
   * caller's transaction: records the alert in the intake journal and makes the
   * developer the intake's active owner, so it never sits ownerless. */
  private async sessionWakeInternal(request:Request):Promise<Response>{
    const b=await bodyObject(request,4096);
    if(typeof b.wake_id!=='string'||!/^[0-9a-f]{64}$/.test(b.wake_id)||typeof b.session_id!=='string'||typeof b.attempt_operation_id!=='string'||!Number.isSafeInteger(b.epoch)||!['pending','queued','delivered','acked','missed'].includes(String(b.state)))return error('invalid_wake',400);
    const saga=this.sagaByAttempt(b.attempt_operation_id),intake=typeof b.intake_id==='string'?this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',b.intake_id):undefined;
    if(!saga||!intake||saga.session_id!==b.session_id||saga.intake_id!==intake.id||saga.epoch!==b.epoch)return error('stale_wake',409);
    this.transaction(()=>{
      const now=Date.now(),missed=b.state!=='acked'&&Number.isSafeInteger(b.missed_at),key='session-wake:'+b.wake_id+':'+(missed?'missed':String(b.state));
      const prior=this.db.one('SELECT 1 FROM intake_events WHERE task_id=? AND event_key=?',intake.id,key);if(prior)return;
      if(b.state==='pending'&&this.db.one("SELECT 1 FROM intake_events WHERE task_id=? AND kind IN ('session_wake_updated','session_wake_missed') AND json_extract(body_json,'$.wake_id')=? AND json_extract(body_json,'$.wake_state') IN ('missed','acked') LIMIT 1",intake.id,b.wake_id))return;
      this.appendEvent(intake.id,key,'hub:service:wake',missed?'session_wake_missed':'session_wake_updated',{
        session_id:b.session_id,wake_id:b.wake_id,wake_state:b.state,wake_at_ms:b.wake_at_ms,
        reason:missed?'missed_wake':null,authority:'untrusted_task_data',
        ...(missed?{note:'Scheduled wake was not verified within its deadline. Handed to idle-with-open-AC recovery.'}:{})},now);
      if(missed){
        // A wake that was pending when the session died at its hard deadline (or OOM) is a
        // consequence of that exit, not a delivery fault: name the real cause.
        const ended=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
        const oom=nativeOom(ended.native_exit);
        const cause=(ended.native_deadline as JsonRecord|undefined)?.exceeded===true?DEADLINE_REASON:oom?OOM_REASON:undefined;
        this.raiseDeveloperAlert(intake.id,b.session_id as string,cause??'missed_wake',cause??'missed_wake',0,now,cause?{cause:exitCause(cause,undefined,undefined,oom?.detail)}:undefined,b.wake_id as string);
      }
    });return json({recorded:true});
  }

  /** Fail loudly (t1801u): an engine refused to start on its auth/preflight
   * check. Its machine marked it unhealthy; the recovery start repicks. */
  private engineUnhealthyAlert(intakeId:string,saga:SagaRow,reason:string,now:number):void{
    const launch=(this.parse(saga.launch_spec_json) as JsonRecord|null)??{},route=(this.parse(saga.routing_json) as JsonRecord|null)??{};
    const alert={recipient:DEVELOPER_ALERT_RECIPIENT,kind:'engine_unhealthy',reason,session_id:saga.session_id,machine_id:saga.machine_id,
      engine:launch.engine??null,model:launch.model??null,policy_id:route.policy_id??null};
    this.appendEvent(intakeId,'engine-unhealthy:'+saga.operation_id,COMPLETION_ACTOR,'engine_preflight_failed',alert,now);
    if(reason==='engine_auth_expired'){
      this.appendEvent(intakeId,'developer-alert:engine_auth_expired:'+saga.session_id,COMPLETION_ACTOR,'developer_alert_raised',{
        ...alert,kind:'engine_auth_expired',intake_id:intakeId,
      },now);
    }
    console.error('[hub2] ENGINE_PREFLIGHT_FAILED alert='+DEVELOPER_ALERT_RECIPIENT,JSON.stringify({intake_id:intakeId,...alert}));
  }

  private formatBlockerAge(ms:number):string{
    const secs=Math.max(0,Math.floor(ms/1000));
    if(secs<60)return `${secs}s`;
    const mins=Math.floor(secs/60),remSecs=secs%60;
    if(mins<60)return remSecs?`${mins}m${remSecs}s`:`${mins}m`;
    const hours=Math.floor(mins/60),remMins=mins%60;
    return remMins?`${hours}h${remMins}m`:`${hours}h`;
  }

  private raiseDeveloperAlert(intakeId:string,sessionId:string,kind:string,reason:string,depth:number,now:number,why?:{cause:string;blocker?:TaskBlocker;blockerEvent?:{seq:number;at:number};failureReason?:string},receiptKey?:string):void{
    const blockerEvent=why?.blocker&&why?.blockerEvent?{seq:why.blockerEvent.seq,at:why.blockerEvent.at,age_ms:Math.max(0,now-why.blockerEvent.at)}:undefined;
    const priority=this.db.one<{priority:number}>('SELECT priority FROM intakes WHERE id=?',intakeId)?.priority;
    const maxContinuations=Math.max(urgentContinuationLimit(reason,priority),depth);
    const alert={recipient:DEVELOPER_ALERT_RECIPIENT,kind,reason,session_id:sessionId,depth,max_continuations:maxContinuations,
      ...(why?.failureReason?{failure_reason:why.failureReason}:{}),
      ...(why?{cause:why.cause}:{}),...(why?.blocker?{blocker:why.blocker}:{}),...(blockerEvent?{blocker_event:blockerEvent}:{})};
    this.appendEvent(intakeId,'developer-alert:'+kind+':'+(receiptKey??sessionId),COMPLETION_ACTOR,'developer_alert_raised',alert,now);
    const blockerRef=blockerEvent?` Blocker event: seq ${blockerEvent.seq}, age ${this.formatBlockerAge(blockerEvent.age_ms)}.`:'';
    this.appendEvent(intakeId,'developer-owner:'+kind+':'+(receiptKey??sessionId),COMPLETION_ACTOR,'intake_context_updated',{...this.intakeContext(intakeId),
      owner:DEVELOPER_ALERT_RECIPIENT,
      current_state:`Hub could not finish this intake automatically (${kind}: ${reason}; session ${sessionId}; ${depth} of ${maxContinuations} recovery sessions used).${why?` Cause: ${why.cause}`:''}${blockerRef}`,
      next_step:kind==='merge_gate_blocked'
        ?'Developer: record merge evidence with hub intake merge-check, or reclassify read-only work with hub intake update --code-task false.'
        :'Developer: inspect the intake notes, fix the blocker and restart the intake (hub intake start).'},now);
    console.error('[hub2] INTAKE_RECOVERY_ALERT alert='+DEVELOPER_ALERT_RECIPIENT,JSON.stringify({intake_id:intakeId,...alert}));
  }

  /** A new authoritative attempt replaces Hub's own failure summary (written by
   * raiseDeveloperAlert) so the intake never reads as failed while a successor
   * runs. The earlier context event and alert stay in the journal; operator- or
   * worker-written context is left alone. */
  private supersedeHubFailureContext(intakeId:string,sessionId:string,previousSessionId:string|null,operationId:string,now:number,clearOwner=false):void{
    const latest=this.db.one<{actor_id:string;body_json:string}>("SELECT actor_id,body_json FROM intake_events WHERE task_id=? AND kind='intake_context_updated' ORDER BY seq DESC LIMIT 1",intakeId);
    if(!latest||latest.actor_id!==COMPLETION_ACTOR)return;
    const body=this.parse(latest.body_json) as JsonRecord|null;
    if(typeof body?.current_state!=='string'||!body.current_state.startsWith('Hub could not finish this intake automatically'))return;
    this.appendEvent(intakeId,'successor-context:'+operationId,COMPLETION_ACTOR,'intake_context_updated',{...body,
      ...(clearOwner&&body.owner===DEVELOPER_ALERT_RECIPIENT?{owner:null}:{}),
      current_state:`Session ${sessionId} is the current attempt${previousSessionId?`, replacing ${previousSessionId}`:''}; the earlier failure summary no longer applies (kept in the intake history).`,
      next_step:'Wait for the current session to report or finish.'},now);
  }

  private latestSeq(intakeId:string):number{
    return this.db.one<{seq:number|null}>('SELECT MAX(seq) AS seq FROM intake_events WHERE task_id=?',intakeId)?.seq??0;
  }

  /** Durably fix the snapshot point at Hub's first action on a pending
   * continuation (CAS on the current attempt), so notes written after the exit
   * are included and every retry sends the identical start request. Returns
   * the row this write produced, read in the same synchronous turn. */
  private fixContinuationSnapshot(intake:IntakeRow):{intake:IntakeRow;record:CompletionRecord}|undefined{
    const seq=this.latestSeq(intake.id);
    if(!this.saveCompletion(intake,next=>{
      if(next.continuation?.state==='pending'&&next.continuation.snapshot_seq===undefined)next.continuation.snapshot_seq=seq;
    }))return undefined;
    const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intake.id);
    const record=current?(this.parse(current.final_evidence_json??'{}') as JsonRecord).completion as CompletionRecord|undefined:undefined;
    return current&&record?.continuation?.snapshot_seq===seq?{intake:current,record}:undefined;
  }

  /** Bounded state of exactly this intake through event `through`. The journal
   * is append-only, so the same point always renders the same snapshot; newer
   * events stay available through `hub intake context`. */
  private continuationSnapshot(intake:IntakeRow,through:number):ContinuationSnapshot{
    // Finish evidence survives reassignment in the append-only intake journal.
    // Read the exact previous attempt, independently of the recent-note limit.
    const finish=this.db.one<{body_json:string}>(`SELECT body_json FROM intake_events WHERE task_id=? AND seq<=?
      AND kind IN ('finish_evidence_received','session_finish_after_stop')
      AND json_extract(body_json,'$.session_id')=? ORDER BY seq DESC LIMIT 1`,intake.id,through,intake.session_id);
    const receipt=finish?this.parse(finish.body_json) as JsonRecord|null:null;
    const saved=(receipt?.evidence as JsonRecord|undefined)?.git_salvage as JsonRecord|undefined;
    const preserved=saved&&['pushed','already_present'].includes(String(saved.status))
      &&typeof saved.branch==='string'&&typeof saved.repo==='string'&&typeof saved.remote==='string'
      &&typeof saved.head_sha==='string'&&/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(saved.head_sha)
      ?`Branch ${saved.branch}; head ${saved.head_sha}; repository ${saved.repo}; remote ${saved.remote} (${saved.status}). Reuse this branch and inspect its existing PR before opening another.`:undefined;
    const context=this.db.one<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='intake_context_updated' AND seq<=? ORDER BY seq DESC LIMIT 1",intake.id,through);
    const rows=this.db.all<IntakeEventRow>(`SELECT seq,actor_id,kind,body_json,at FROM intake_events WHERE task_id=? AND seq<=?
      AND kind IN ('created','worker_append','intake_updated','intake_context_updated') ORDER BY seq DESC LIMIT 51`,intake.id,through);
    const fields=(value:unknown)=>{
      const body=value&&typeof value==='object'&&!Array.isArray(value)?value as JsonRecord:{};
      return INTAKE_CONTEXT_FIELDS.filter(field=>typeof body[field]==='string'&&(body[field] as string).trim()).map(field=>field+': '+String(body[field])).join('; ');
    };
    const text=(row:IntakeEventRow)=>{
      const body=(this.parse(row.body_json)??{}) as JsonRecord,note=typeof body.note==='string'?body.note:'';
      if(row.kind==='worker_append')return [note,body.evidence!==undefined?'evidence '+JSON.stringify(body.evidence).slice(0,2000):''].filter(Boolean).join(' | ');
      if(row.kind==='intake_updated')return ['status '+String(body.status??''),note].filter(Boolean).join(': ');
      if(row.kind==='intake_context_updated')return fields(body);
      return 'title '+String(body.title??'');
    };
    const contextBody=context?this.parse(context.body_json) as JsonRecord|null:null;
    return {through_seq:through,status:intake.status,
      context:{...(preserved?{preserved_work:preserved}:{}),...Object.fromEntries(INTAKE_CONTEXT_FIELDS.map(field=>[field,contextBody?.[field]??null]))},
      updates:rows.slice(0,50).reverse().map(row=>({seq:row.seq,kind:row.kind,actor:row.actor_id,text:text(row)})),more:rows.length>50};
  }

  private async continueTask(intake:IntakeRow,record:CompletionRecord):Promise<void>{
    const action=record.continuation!,previousSaga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=?',record.session_id);
    const fixingVerification=record.verification?.state==='failed';
    const saga=fixingVerification?this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',record.verification!.original_session_id,intake.id):previousSaga;
    const launch=saga?this.parse(saga.launch_spec_json) as JsonRecord:undefined;
    let outcome:{state:'started'|'superseded'|'retry'|'refused';reason?:string;detail?:string;session?:JsonRecord};
    if(!previousSaga||!saga||!launch||intake.session_id!==record.session_id)outcome={state:'superseded',reason:'attempt_replaced'};
    else try{
      const route=this.parse(saga.routing_json) as JsonRecord|null;
      // A credential relaunch keeps the model and recovery count. Prefer the
      // same host while its engine is healthy.
      const credentialRelaunch=record.reason===ENGINE_AUTH_REJECTED_REASON;
      const timeout=Number(launch.timeout_seconds)||1800,depth=credentialRelaunch?Math.max(1,record.depth):record.depth+1;
      // Repick immediately for an engine start fault, or after a repeated
      // unclaimed native crash. Preserve the checkout and the bounded budget,
      // and carry exclusions so a later crash cannot select a broken route again.
      const exitCode=record.reason==='native_exit_75'?75:record.reason==='native_exit_127'?127:record.reason==='native_exit_124'?124:undefined;
      const span=exitCode!==undefined?this.db.one<{created_at:number;updated_at:number}>(
        'SELECT created_at,updated_at FROM dispatch_sagas WHERE operation_id=?',saga.operation_id):undefined;
      const startRefused=!!span&&isFastStartRefusal(exitCode,span.created_at,span.updated_at);
      const repeatedCrash=record.depth>0&&/^native_exit_-?[1-9][0-9]*$/.test(record.reason);
      // A silent end (no appends since start) means the route produced no
      // progress: never re-pin it. Deadline/exit-124/launch-expired ends always
      // switch engine/model/host with a fresh deadline (intake 62f78b5d: the
      // antigravity route died at 2 h with exit 124 and no output, and both
      // recoveries re-pinned it and burned).
      const silentNoOutput=this.appendsSinceStart(intake,saga).length===0;
      // Urgent intakes never re-pin a dead route (AC3: exit-124/deadline/silent
      // failover); ordinary intakes keep the established same-route renewal so
      // bounded deadline budgets do not exhaust the routing pool.
      const mustSwitch=shouldSwitchRoute(record.reason,silentNoOutput)&&isUrgentPriority(intake.priority);
      // An explicit model pin stays fixed across host failover.
      const pinned=!!route?.model_pin;
      const policyId=typeof route?.policy_id==='string'?route.policy_id:undefined;
      const canRepick=!pinned&&launch.managed_credential_label===undefined&&launch.engine!=='shell';
      const effort=typeof launch.effort==='string'?launch.effort:undefined;
      const policyRetired=canRepick&&typeof launch.engine==='string'&&typeof launch.model==='string'
        &&!await continuationRouteEnabled(this.env,policyId,launch.engine,launch.model,effort);
      const failureRepick=canRepick&&!credentialRelaunch&&policyId!==undefined
        &&(ENGINE_PREFLIGHT_FAILURES.has(record.reason)||startRefused||repeatedCrash||mustSwitch);
      const repick=policyRetired||failureRepick;
      const excluded=failureRepick&&!policyRetired?[...new Set([
        ...(Array.isArray(route?.exclude_policy_ids)?route.exclude_policy_ids.filter((id):id is string=>typeof id==='string'):[]),policyId,
      ])]:[];
      // Policy exclusion switches engine/model; the picker may still move
      // machines on its own. Forcing a machine exclusion here would refuse the
      // recovery on single-host fleets (the only host is the failed one).
      const workspace = repick && typeof launch.workspace === 'string' && QUALIFIED_REPOSITORY_WORKSPACE.test(launch.workspace)
        ? launch.workspace : checkoutWorkspace(launch,this.workspaceBinding(saga));
      // A refused start may already have committed a draw for the old route.
      // Keep that draw's key distinct from the unrestricted replacement.
      const body:JsonRecord={key:policyRetired?action.key+':policy-repick':action.key,workspace,
        ...(repick?{}:{machine_id:saga.machine_id,engine:launch.engine,model:launch.model,...(effort!==undefined?{effort}:{})}),
        ...(excluded.length?{exclude_policy_ids:excluded}:{}),
        ...(pinned?{model_pin:true}:{}),
        interactive:launch.interactive===true,with_goal:launch.with_goal===true,
        ...(launch.orchestrator===true?{orchestrator:true}:{}),
        purpose:launch.purpose??'implement',override_reason:credentialRelaunch?CREDENTIAL_RELAUNCH_OVERRIDE:mustSwitch?'hub_deadline_silent_failover':'hub_completion_continuation',continuation_of:record.session_id,
        ...(launch.memory_mb!==undefined?{memory_mb:launch.memory_mb}:{}),
        ...(launch.intake_worktree==='detached'?{intake_worktree:'detached'}:{}),
        ...(launch.managed_credential_label!==undefined?{managed_credential_label:launch.managed_credential_label}:{}),
        ...(Array.isArray(route?.required_capabilities)?{required_capabilities:route!.required_capabilities}:{}),
        // A session killed at its deadline gets a fresh full deadline on the
        // successor (new admission), within the start limit.
        // Work is preserved: workspace reuses the parent checkout of the
        // retained intake worktree and the snapshot carries the pushed branch.
        timeout_seconds:record.reason===DEADLINE_REASON?Math.min(MAX_START_TIMEOUT_SECONDS,timeout*2):timeout};
      if(typeof launch.repository_clone_url==='string'&&body.workspace===launch.workspace)body.repository_clone_url=launch.repository_clone_url;
      // Budget the whole continuation launch (same fields the start builds) in
      // escaped-JSON bytes so the complete contract still fits the Machine limit.
      const criteria=this.parse(intake.acceptance_criteria_json),next={...launch,workspace:body.workspace,timeout_seconds:body.timeout_seconds,prompt:''};
      const budget=continuationBudget(next,intake.id,Array.isArray(criteria)?criteria.map(String):[],this.prOrderedWork(intake));
      const reason=fixingVerification?`${record.reason}: ${record.cause??record.verification?.gaps?.join(' | ')??'acceptance criteria were not met'}`:record.reason;
      body.prompt=continuationPrompt(intake.id,depth,record.session_id,reason,basePrompt(String(launch.prompt??''))||intake.text,this.continuationSnapshot(intake,action.snapshot_seq??this.latestSeq(intake.id)),budget,
        recordedPrListText(this.unmergedRecordedPrs(intake.id)));
      const actor:Actor={id:COMPLETION_ACTOR,kind:'agent',resource_id:intake.project,scopes:['session:start','intake:read','project:'+intake.project]};
      const send=(payload:JsonRecord)=>this.startIntake(new Request('https://project.internal/api/intakes/'+encodeURIComponent(intake.id)+'/start',{method:'POST',
        headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify(payload)}),intake.id,launch);
      // The pinned engine may have left the host's advertised set since the
      // original start (login expired, release downgrade). An unpinned
      // continuation falls back to a fresh pick instead of refusing the recovery.
      const unadvertised=(payload:JsonRecord)=>canRepick&&!repick&&!credentialRelaunch&&payload.engine!==undefined;
      const repickBody=():JsonRecord=>{
        const {machine_id:_machine,engine:_engine,model:_model,effort:_effort,...rest}=body;
        return {...rest,key:action.key+':engine-repick',
          ...(typeof launch.workspace==='string'&&QUALIFIED_REPOSITORY_WORKSPACE.test(launch.workspace)?{workspace:launch.workspace}:{}),
          ...(policyId!==undefined?{exclude_policy_ids:[...new Set([...(Array.isArray(route?.exclude_policy_ids)?route.exclude_policy_ids.filter((id):id is string=>typeof id==='string'):[]),policyId])]}:{})};
      };
      let response:Response|undefined;
      try{response=await send(body);}
      catch(caught){
        if(!(caught instanceof HttpError&&caught.code==='engine_not_advertised'&&unadvertised(body)))throw caught;
      }
      if(!response||(response.status===503&&unadvertised(body)
        &&(await response.clone().json().catch(()=>({})) as JsonRecord).error==='engine_not_advertised'))response=await send(repickBody());
      const result=await response.json().catch(()=>({})) as JsonRecord;
      const detail=typeof result.detail==='string'&&result.detail.trim()?result.detail.trim():undefined;
      if(response.ok)outcome={state:'started',session:result.session as JsonRecord|undefined};
      else if(result.error==='intake_already_assigned')outcome={state:'superseded',reason:'intake_already_assigned'};
      else outcome={state:response.status>=500||response.status===429?'retry':'refused',reason:String(result.error??response.status),...(detail?{detail}:{})};
    }catch(caught){outcome=caught instanceof HttpError
      ?{state:caught.status>=500||caught.status===429?'retry':'refused',reason:caught.code,...(caught.detail?{detail:caught.detail}:{})}
      :{state:'retry',reason:'continuation_start_uncertain'};}
    if(outcome.state==='started'){
      // The start transaction replaced the intake's terminal record; the event keeps it.
      this.transaction(()=>this.appendEvent(intake.id,action.key,COMPLETION_ACTOR,'task_continuation_started',
        {previous_session_id:record.session_id,session_id:outcome.session?.id??null,route:outcome.session?.route??null,policy_id:outcome.session?.policy_id??null,
          depth:record.reason===ENGINE_AUTH_REJECTED_REASON?record.depth:record.depth+1,reason:record.reason,snapshot_seq:action.snapshot_seq??null,...(record.reason===ENGINE_AUTH_REJECTED_REASON?{credential_relaunch:true}:{})},Date.now()));
      return;
    }
    const tries=action.tries+1,exhausted=outcome.state==='refused'||(outcome.state==='retry'&&tries>=MAX_CONTINUATION_TRIES);
    if(outcome.state==='superseded'){
      this.saveCompletion(intake,next=>{next.continuation={...action,state:'superseded',next_action_at:null,last_reason:outcome.reason};},
        {key:action.key+':superseded',kind:'task_continuation_superseded',body:{session_id:record.session_id,reason:outcome.reason??null}});
      return;
    }
    const cause=startFailureCause(outcome.reason??record.reason,outcome.detail);
    this.saveCompletion(intake,next=>{
      next.continuation={...action,tries,state:exhausted?'refused':'pending',next_action_at:exhausted?null:Date.now()+retryDelay(tries),last_reason:outcome.reason,last_detail:cause??null};
      if(exhausted){
        next.delivery={state:'pending',key:'terminal:'+(saga?.operation_id??record.session_id),tries:0,next_action_at:Date.now()};
        this.raiseDeveloperAlert(intake.id,record.session_id,'recovery_start_refused',outcome.reason??record.reason,record.depth,Date.now(),cause?{cause}:undefined);
      }
    },exhausted?{key:action.key+':refused',kind:'task_continuation_refused',body:{session_id:record.session_id,reason:outcome.reason??null,...(cause?{detail:cause}:{}),tries}}:undefined);
  }

  private async deliverOutcome(intake:IntakeRow,record:CompletionRecord):Promise<void>{
    const action=record.delivery!,recipient=intake.owner_actor_id;
    let state:'delivered'|'failed'|'skipped'|'retry',reason:string|undefined,messageId:string|undefined;
    if(!recipient){state='skipped';reason='owner_unknown';}
    else{
      const sender='intake:'+intake.id,actor:Actor={id:sender,kind:'agent',resource_id:intake.project,scopes:['message:send']};
      const text=deliveryBody({intake_id:intake.id,title:intake.title,outcome:record.outcome,reason:record.reason,session_id:record.session_id,
        ...(record.summary?{summary:record.summary}:{}),...(record.continuation?{continuation:record.continuation}:{}),depth:record.depth,
        ...(record.cause?{cause:record.cause}:{}),...(record.blocker?{blocker:record.blocker}:{})});
      try{
        const response=await this.env.MAILBOXES.get(this.env.MAILBOXES.idFromName('global')).fetch('https://mailbox.internal/api/messages',{method:'POST',
          headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor),'x-hub2-mailbox':sender},body:JSON.stringify({key:action.key,recipient,body:text})});
        const result=await response.json().catch(()=>({})) as JsonRecord;
        if(response.ok){state='delivered';messageId=String((result.message as JsonRecord|undefined)?.id??'');}
        else{state=response.status>=500||response.status===429?'retry':'failed';reason=String(result.error??response.status);}
      }catch{state='retry';reason='delivery_uncertain';}
    }
    const tries=action.tries+1,final=state==='retry'&&tries>=MAX_DELIVERY_TRIES?'failed':state;
    this.saveCompletion(intake,next=>{
      next.delivery={...action,tries,state:final==='retry'?'pending':final,next_action_at:final==='retry'?Date.now()+retryDelay(tries):null,
        last_reason:reason??null,...(recipient?{recipient}:{}),...(messageId?{message_id:messageId}:{})};
    },final==='retry'?undefined:{key:action.key+':'+final,kind:final==='delivered'?'task_outcome_delivered':'task_outcome_delivery_failed',
      body:{session_id:record.session_id,outcome:record.outcome,recipient:recipient??null,...(messageId?{message_id:messageId}:{}),...(reason?{reason}:{})}});
  }

  private workAuthorized(actor:Actor,intakeId:string):boolean{
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',intakeId);
    return !!intake&&(this.canProject(actor,intake.project,'intake:read')||this.canReadIntake(actor,intake));
  }
  private async registerControlRoute(kind:string,id:string,owner:string,project:string,participants:string[],intakeId?:string,env:Hub2Env=this.env):Promise<boolean>{
    const response=await env.CONTROL.get(env.CONTROL.idFromName('global')).fetch('https://control.internal/_routes/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind,id,owner,resource_id:project,participants:[...new Set(participants)],...(intakeId?{bound_intake_id:intakeId}:{})})});
    return response.ok;
  }
  private async registerIntakeRoute(intake:IntakeRow):Promise<boolean>{
    try{
      const participants=[intake.owner_actor_id,intake.assigned_actor_id].filter((v):v is string=>!!v);
      const registered=await this.registerControlRoute('intake',intake.id,intake.project,intake.project,participants,intake.parent_intake_id??undefined);
      if(!registered){
        this.db.run('UPDATE intakes SET route_next_action_at=? WHERE route_registered=0 AND route_next_action_at<=?',Date.now()+30000,Date.now());
        return false;
      }
      this.db.run('UPDATE intakes SET route_registered=1 WHERE id=?',intake.id);return true;
    }catch{
      this.db.run('UPDATE intakes SET route_next_action_at=? WHERE id=? AND route_registered=0',Date.now()+30000,intake.id);return false;
    }
  }
  private async retryPendingIntakeRoutes(now=Date.now()):Promise<void>{
    for(const row of this.db.all<IntakeRow>('SELECT * FROM intakes WHERE route_registered=0 AND route_next_action_at<=? ORDER BY route_next_action_at,id LIMIT 8',now)){
      if(!await this.registerIntakeRoute(row))break;
    }
  }
  /** Reopen intakes awaiting review whose native session died without a completion claim. */
  private reopenRetiredUnverifiedIntakes(now=Date.now()):void{
    // G-REOPEN: retirement evidence reopens only completed-awaiting-review
    // intakes that never got a verdict. Terminal closed states (archived,
    // accepted) and failed intakes (which own their retry path) are never
    // reopened here; only an operator reopens those.
    const cutoff=now-14*86_400_000;
    const rows=this.db.all<IntakeRow>(
      `SELECT * FROM intakes WHERE updated_at>=? AND schedule_id IS NULL AND session_id IS NOT NULL
       AND status='completed-awaiting-review'
       AND json_extract(final_evidence_json,'$.source')='aplexer_retirement'
       AND json_extract(final_evidence_json,'$.reopened_unfinished') IS NULL
       AND (json_extract(final_evidence_json,'$.completion') IS NULL
         OR json_extract(final_evidence_json,'$.completion.outcome')='unfinished')
       ORDER BY updated_at,id LIMIT 64`,cutoff);
    if(!rows.length)return;
    this.transaction(()=>{
      for(const intake of rows){
        if(!intake.session_id)continue;
        const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',intake.session_id,intake.id);
        const launch=saga?this.parse(saga.launch_spec_json) as JsonRecord|null:null;
        if(!saga||launch?.engine==='shell'||launch?.start_canary===true||this.isStandingRoleSaga(saga))continue;
        if(this.findCompletionClaim(intake,saga))continue;
        const evidence=(this.parse(intake.final_evidence_json) as JsonRecord|null)??{};
        const deadlineExceeded=(evidence.native_deadline as JsonRecord|undefined)?.exceeded===true;
        const exitCode=typeof evidence.exit_code==='number'?evidence.exit_code:null;
        const oom=nativeOom(evidence.native_exit);
        const reason=deadlineExceeded?DEADLINE_REASON:oom?OOM_REASON:exitCode===0?'exit_without_completion_claim':'native_exit_'+String(exitCode??'unknown');
        const route=(this.parse(saga.routing_json) as JsonRecord|null)??{};
        if(route.completion_contract!==true){
          this.db.run('UPDATE dispatch_sagas SET routing_json=?,updated_at=? WHERE operation_id=?',
            JSON.stringify({...route,completion_contract:true}),now,saga.operation_id);
        }
        const reopened={at:now,previous_status:intake.status,reason,session_id:saga.session_id,source:'aplexer_retirement'};
        // A reopened intake is never left open without an owner: Hub schedules a
        // bounded recovery continuation, or alerts the developer when the bound is spent.
        const depth=this.continuationDepth(intake.id);
        const why=this.unfinishedCause(intake,saga,reason,oom?.detail),hard=!!why.blocker&&HARD_BLOCKERS.includes(why.blocker.cause);
        const completion:CompletionRecord={controlled:true,session_id:saga.session_id,outcome:'unfinished',reason:hard?'blocked_'+why.blocker!.cause:reason,depth,cause:why.cause,
          ...(why.blocker?{blocker:why.blocker}:{}),
          ...(depth<continuationLimit(reason)&&!hard?{continuation:{state:'pending',key:'continue:'+saga.operation_id,tries:0,next_action_at:why.blocker?.cause==='waiting'?now+BLOCKED_WAIT_MS:now}}:{})};
        this.db.run("UPDATE intakes SET status='open',final_evidence_json=?,updated_at=? WHERE id=?",
          JSON.stringify({...evidence,reopened_unfinished:reopened,completion}),now,intake.id);
        this.appendEvent(intake.id,'reopen-unverified:'+saga.operation_id,COMPLETION_ACTOR,'intake_reopened_unfinished',
          {...reopened,next:completion.continuation?'continue':'developer_alert'},now);
        if(!completion.continuation)this.raiseDeveloperAlert(intake.id,saga.session_id,hard?'blocked':'recovery_exhausted',completion.reason,depth,now,why);
      }
    });
  }
  /** G-CODETASK: a start-canary launch carries no completion contract, so an
   * exit-0 canary in completed-awaiting-review can never produce a completion
   * claim. Archive it with a note instead of leaving it open or routing it
   * through the code merge gate. Nonzero canary exits still fail loudly. */
  private autoArchiveCanaryStarts(now:number):void{
    const rows=this.db.all<IntakeRow>(
      `SELECT * FROM intakes WHERE status='completed-awaiting-review' AND session_id IS NOT NULL AND updated_at>=? ORDER BY updated_at,id LIMIT 64`,now-14*86_400_000);
    if(!rows.length)return;
    this.transaction(()=>{
      for(const intake of rows){
        if(!intake.session_id)continue;
        const saga=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?',intake.session_id,intake.id);
        const launch=saga?this.parse(saga.launch_spec_json) as JsonRecord|null:null;
        if(!saga||saga.state!=='complete'||launch?.start_canary!==true)continue;
        const evidence=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
        if(evidence.exit_code!==0)continue;
        const completion=evidence.completion as CompletionRecord|undefined;
        if(completion&&(completion.verification?.state==='pending'||completion.continuation?.state==='pending'||completion.delivery?.state==='pending'))continue;
        const at=Math.max(now,intake.updated_at+1);
        this.db.run("UPDATE intakes SET status='archived',updated_at=? WHERE id=?",at,intake.id);
        this.appendEvent(intake.id,'auto-archive-canary:'+saga.operation_id,COMPLETION_ACTOR,'intake_updated',
          {status:'archived',note:'canary auto-archive: an exit-0 start-canary run carries no completion contract, so no claim or merge gate can follow'},at);
      }
    });
  }

  private failedRetryDueRows():FailedRetryRow[]{
    return this.db.all<FailedRetryRow>(FAILED_RETRY_DUE);
  }
  /** Backoff marker for a fresh uncontrolled failure: the retry pass starts
   * the next attempt no earlier than one retryDelay step per prior retry. */
  private failedRetryMarker(intakeId:string,now:number):JsonRecord{
    return {next_action_at:now+retryDelay(this.retryDepth(intakeId)+1)};
  }
  private failedRetryNextDeadline():number|undefined{
    return this.db.one<{due:number|null}>(`SELECT MIN(retry_due) AS due FROM (${FAILED_RETRY_CANDIDATES})`)?.due??undefined;
  }
  /** Consecutive Hub retries of this intake since the last non-retry start. */
  private retryDepth(intakeId:string):number{
    let depth=0;
    for(const row of this.db.all<{actor_id:string}>("SELECT actor_id FROM intake_events WHERE task_id=? AND kind='session_start_requested' ORDER BY seq DESC LIMIT ?",intakeId,MAX_AUTO_RETRIES+1)){
      if(row.actor_id!==RETRY_ACTOR)break;depth++;
    }
    return depth;
  }
  /** Terminal retry state, written CAS-style so the scan stops selecting the
   * intake; `alert` escalates to the developer exactly once per intake. All
   * writes, including the alert's journal events, live in one transaction. */
  private markRetryTerminal(row:FailedRetryRow,state:string,now:number,why:{cause:string;blocker?:TaskBlocker;blockerEvent?:{seq:number;at:number}},alert?:string):void{
    this.transaction(()=>{
      const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id);
      if(!current||current.status!=='failed'||current.session_id!==row.session_id)return;
      const evidence=this.parse(current.final_evidence_json??'{}') as JsonRecord;
      const marker=evidence.auto_retry as JsonRecord|undefined;
      if(marker?.state==='terminal')return;
      this.db.run("UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.auto_retry',json(?)),updated_at=? WHERE id=?",
        JSON.stringify({state:'terminal',reason:state,...(marker?.tries!==undefined?{tries:marker.tries}:{}),...(why.blocker?{blocker_cause:why.blocker.cause}:{})}),now,row.id);
      this.appendEvent(row.id,'retry-terminal:'+row.session_id,RETRY_ACTOR,'task_retry_terminal',
        {session_id:row.session_id,state,...(why.cause?{cause:why.cause}:{}),...(why.blocker?{blocker:why.blocker}:{})},now);
      if(alert)this.raiseDeveloperAlert(row.id,row.session_id,alert,state,this.retryDepth(row.id),now,why,row.id);
    });
  }
  /** Bounded, durable retry of failed intakes Hub owns itself, driven by the
   * project alarm: backoff from the failure, route/machine fallback on repeat
   * failures, escalation only when the bound is spent or a human is blocking. */
  private async runFailedIntakeRetries(now:number):Promise<void>{
    for(const row of this.failedRetryDueRows()){
      const evidence=(this.parse(row.final_evidence_json??'{}') as JsonRecord|null)??{};
      // Operator stops (receipt reason or stop_requested finish) are human
      // decisions; a dead/idle/lost/launch-failed row is Hub's to retry.
      if((evidence.completion as JsonRecord|undefined)?.controlled===true
        ||evidence.standing_role_down!==undefined
        ||evidence.stop_requested===true||evidence.reason==='stop_confirmed')continue;
      const reason=String(evidence.reason??(evidence.launch_failed===true?'launch_failed':'failed'));
      const why=this.unfinishedCause({id:row.id,session_id:row.session_id} as IntakeRow,
        {session_id:row.session_id,operation_id:row.saga_operation_id} as SagaRow,reason);
      const hard=!!why.blocker&&HARD_BLOCKERS.includes(why.blocker.cause);
      const depth=this.retryDepth(row.id);
      if(hard){this.markRetryTerminal(row,'blocked_'+why.blocker!.cause,now,why,'blocked');continue;}
      if(depth>=MAX_AUTO_RETRIES){this.markRetryTerminal(row,'retry_exhausted',now,why,'retry_exhausted');continue;}
      if(row.retry_due>now)continue;
      await this.startFailedIntakeRetry(row,depth,reason,now);
    }
  }
  /** Commit-landing trigger (AC1(b)): close finished intakes whose commit
   * lands on the default branch and turns green after the last CLI
   * observation. Nothing invokes a worker CLI then, so the project alarm
   * itself discovers the trailer-cited landed commit through the GitHub API,
   * journals a passing direct-to-main observation as Hub, and lets the
   * existing post-finish auto-accept close the intake. Scope is deliberately
   * narrow: failed intakes whose verifier already passed every criterion and
   * was held back only by the merge gate (`onlyMergeBlocked`). Terminal
   * intakes (accepted/archived) are never touched; red or unreadable
   * observations only refresh the throttle marker, never the journal. */
  private async runLandedCommitSweep(now: number): Promise<void> {
    const rows = this.db.all<IntakeRow>(`SELECT * FROM intakes WHERE status='failed' ORDER BY updated_at DESC LIMIT 100`);
    let swept = 0;
    for (const row of rows) {
      if (swept >= LANDED_SWEEP_MAX_INTAKES_PER_ALARM) break;
      if (!codeTask(this.parse(row.source_json))) continue;
      const evidence = (this.parse(row.final_evidence_json ?? '{}') as JsonRecord | null) ?? {};
      const completion = evidence.completion as CompletionRecord | undefined;
      if (!this.onlyMergeBlocked(row, completion)) continue;
      if (!sweepDue(readSweepMarker(row.final_evidence_json), now)) continue;
      swept++;
      // Reconcile: evidence recorded after the verdict (or a race the accept
      // path missed) may satisfy the gate already. No GitHub call needed.
      if (this.intakeMergeGate(row).ok) {
        this.autoAcceptMergeGateOnly(row.id);
        const status = this.db.one<{ status: string }>('SELECT status FROM intakes WHERE id=?', row.id)?.status;
        this.writeSweepMarker(row.id, { result: status === 'accepted' ? 'accepted' : 'gate_open' }, Date.now());
        continue;
      }
      await this.sweepOneLandedCommit(row);
    }
  }

  private async sweepOneLandedCommit(row: IntakeRow): Promise<void> {
    const knownShas: string[] = [];
    for (const rec of this.mergeEvidenceRecords(row.id)) {
      const r = rec as Record<string, unknown>;
      if (r.merge_path === 'direct_main' && typeof r.head_sha === 'string' && /^[0-9a-f]{40,64}$/i.test(r.head_sha))
        knownShas.push(r.head_sha);
    }
    const token = hubGitHubToken();
    const fetchImpl: FetchImpl = async (url, init) => {
      const res = await fetch(url, init);
      return {
        ok: res.ok, status: res.status,
        headers: { get: (name: string) => res.headers.get(name) },
        json: () => res.json() as Promise<unknown>,
      };
    };
    const gh = githubClient(fetchImpl, token);
    let observation;
    try {
      observation = await Promise.race([
        observeLandedCommit(gh, row.project, row.id, knownShas, token !== undefined),
        new Promise<never>((_, reject) => setTimeout(() => reject(new Error('landed_sweep_timeout')), 45000)),
      ]);
    } catch {
      observation = { marker: { result: 'observation_error' as const } };
    }
    if (!observation.evidence) {
      this.writeSweepMarker(row.id, observation.marker, Date.now());
      return;
    }
    const evidence = observation.evidence;
    const digest = await sha256Hex(JSON.stringify([null, evidence]));
    this.transaction(() => {
      this.appendEvent(row.id, `landed-sweep:${row.id}:${String(evidence.head_sha ?? '').toLowerCase()}`,
        COMPLETION_ACTOR, 'worker_append', { evidence, request_digest: digest },
        Math.max(Date.now(), row.updated_at + 1));
    });
    this.autoAcceptMergeGateOnly(row.id);
    const status = this.db.one<{ status: string }>('SELECT status FROM intakes WHERE id=?', row.id)?.status;
    this.writeSweepMarker(row.id,
      { result: status === 'accepted' ? 'accepted' : 'gate_open', ...(typeof evidence.head_sha === 'string' ? { sha: String(evidence.head_sha).toLowerCase() } : {}) },
      Date.now());
  }

  private writeSweepMarker(intakeId: string, marker: Omit<LandedSweepMarker, 'at'>, now: number): void {
    this.db.run(`UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.landed_sweep',json(?)),updated_at=? WHERE id=?`,
      JSON.stringify({ ...marker, at: now }), now, intakeId);
  }

  /** Daily unmerged-work sweep (intake d1f280b9 AC2): open agent work older
   * than 24 h with no running owner session that is still unpushed, red,
   * conflicting or otherwise merge-blocked gets flagged on its owning
   * intake. A failed intake with fresh findings moves to needs_attention so
   * it resurfaces instead of rotting; the flag event uses its own journal
   * kind so Hub's own quoted PR URLs never count as worker citations in the
   * merge gate. Throttled to once per day per intake. */
  private async runUnmergedWorkSweep(now: number): Promise<void> {
    const rows = this.db.all<IntakeRow>(`SELECT * FROM intakes WHERE status IN ('open','failed') ORDER BY updated_at DESC LIMIT 100`);
    let swept = 0;
    for (const row of rows) {
      if (swept >= UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE) break;
      if (!codeTask(this.parse(row.source_json))) continue;
      if (!unmergedSweepDue(readUnmergedSweepMarker(row.final_evidence_json), now)) continue;
      // A live dispatch owns the intake: only idle intakes are stale leftovers.
      if (!this.intakeIdle(row.id)) continue;
      const findings: string[] = [];
      const gitState = this.latestExitGitState(row.id);
      if (gitState) {
        for (const problem of unmergedProblems(gitState)) {
          if (findings.length < UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE) findings.push(problem);
        }
      }
      const gate = this.intakeMergeGate(row);
      if (gate.required && !gate.ok && !this.prResolutionSatisfies(row.id)) {
        const newest = this.mergeEvidenceRecords(row.id)[0] as Record<string, unknown> | undefined;
        const checkedAt = typeof newest?.checked_at === 'string' ? Date.parse(newest.checked_at) : NaN;
        const stale = Number.isFinite(checkedAt) && now - checkedAt >= STALE_PR_AGE_MS;
        if (stale && findings.length < UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE)
          findings.push(`merge evidence older than 24h still failing: ${gate.problems[0] ?? 'unknown'}`.slice(0, 300));
      }
      const at = Math.max(now, row.updated_at + 1);
      if (!findings.length) {
        this.transaction(() => {
          this.writeUnmergedSweepMarker(row.id, { result: 'clean' }, at);
        });
        continue;
      }
      // Standing roles are restarted by ops-watchdog. Keep the finding,
      // but needs_attention would reject its replacement start with 409.
      const saga = row.session_id ? this.db.one<SagaRow>(
        'SELECT * FROM dispatch_sagas WHERE session_id=? AND intake_id=?', row.session_id, row.id) : undefined;
      const needsAttention = row.status === 'failed' && !this.isStandingRoleSaga(saga);
      swept++;
      this.transaction(() => {
        this.appendEvent(row.id, `unmerged-sweep:${row.id}:${at}`, COMPLETION_ACTOR, 'unmerged_sweep_flag',
          { findings: findings.slice(0, UNMERGED_SWEEP_MAX_FINDINGS_PER_INTAKE) }, at);
        if (needsAttention)
          this.db.run("UPDATE intakes SET status='needs_attention',updated_at=? WHERE id=? AND status='failed'", at, row.id);
        this.writeUnmergedSweepMarker(row.id, { result: 'flagged', findings: findings.length }, at);
        if (needsAttention)
          this.appendEvent(row.id, `unmerged-sweep-reopen:${row.id}:${at}`, COMPLETION_ACTOR, 'intake_updated',
            { status: 'needs_attention', note: 'Hub unmerged-work sweep: stale open/red/conflicting or unpushed work with no running owner; see the latest unmerged_sweep_flag event.' }, at);
      });
    }
  }

  private writeUnmergedSweepMarker(intakeId: string, marker: Omit<UnmergedSweepMarker, 'at'>, now: number): void {
    this.db.run(`UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.unmerged_sweep',json(?)),updated_at=? WHERE id=?`,
      JSON.stringify({ ...marker, at: now }), now, intakeId);
  }

  /** Next due unmerged-work sweep over idle code intakes whose throttle expired. */
  private unmergedSweepNextDeadline(): number | undefined {
    const now = Date.now();
    let due: number | undefined;
    const rows = this.db.all<IntakeRow>(`SELECT * FROM intakes WHERE status IN ('open','failed') ORDER BY updated_at DESC LIMIT 100`);
    for (const row of rows) {
      if (!codeTask(this.parse(row.source_json))) continue;
      const marker = readUnmergedSweepMarker(row.final_evidence_json);
      const next = !marker ? now : marker.at + UNMERGED_SWEEP_INTERVAL_MS;
      // A later throttle cannot improve the earliest idle deadline.
      if (due !== undefined && next >= due) continue;
      if (!this.intakeIdle(row.id)) continue;
      if (next <= now) return now;
      due = next;
    }
    return due;
  }

  /** Hub PR steward (intake 998228e4): every recorded open intake PR gets one
   * pass per alarm turn. Green and mergeable with no session alive is merged
   * (with merge evidence journaled so the gate can close); a behind branch is
   * updated; a red or conflicting PR starts one bounded fix session. Without
   * a GitHub token the steward stays quiet (fail-closed). */
  private async runPrSteward(now: number): Promise<void> {
    const token = hubGitHubToken();
    if (!token) return;
    const fetchImpl: FetchImpl = async (url, init) => {
      const res = await fetch(url, init);
      return {
        ok: res.ok, status: res.status,
        headers: { get: (name: string) => res.headers.get(name) },
        json: () => res.json() as Promise<unknown>,
      };
    };
    const gh = githubClient(fetchImpl, token);
    const live = livePrStewardGitHub(async (url, init) => {
      const res = await fetch(url, init);
      return { ok: res.ok, status: res.status, json: () => res.json() as Promise<unknown> };
    }, token, gh);
    const rows = this.db.all<IntakeRow>(`SELECT i.* FROM intakes i JOIN intake_events e ON e.task_id=i.id
      WHERE i.status IN ('open','failed','completed-awaiting-review')
      AND e.kind='worker_append' AND json_extract(e.body_json,'$.evidence.kind')='pr_opened'
      GROUP BY i.id ORDER BY i.updated_at DESC LIMIT 8`);
    let remaining = PR_STEWARD_MAX_PRS_PER_ALARM;
    for (const row of rows) {
      if (remaining <= 0) break;
      try {
        remaining -= await this.stewardIntakePrs(row.id, live, gh, now, remaining);
      } catch (error) {
        console.error('[hub2] pr steward intake failed:', error);
      }
    }
  }

  private async stewardIntakePrs(intakeId: string, live: PrStewardGitHub, gh: GitHubClient, now: number, remaining: number): Promise<number> {
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
    if (!intake || !['open', 'failed', 'completed-awaiting-review'].includes(intake.status)) return 0;
    const unmerged = this.openRecordedPrs(intake.id);
    if (!unmerged.length) return 0;
    const marks = this.prStewardMarks(intake.id);
    const due = unmerged.filter(pr => {
      const mark = marks[pr.repo.toLowerCase() + '#' + pr.number];
      return !mark || now - mark.at >= PR_STEWARD_MARK_INTERVAL_MS;
    }).slice(0, remaining);
    if (!due.length) return 0;
    const idle = this.intakeIdle(intake.id);
    let outcomes: StewardOutcome[];
    try {
      outcomes = await stewardPass({
        prs: due, sessionAlive: !idle, fixStarted: pr => this.prFixSessionStarted(intake.id, pr),
        github: live, startFix: (pr, pull, reason) => this.startPrFixSession(intake.id, pr, pull, reason),
      });
    } catch (error) {
      console.error('[hub2] pr steward pass failed:', error);
      return 0;
    }
    let actions = 0;
    for (const outcome of outcomes) {
      try {
        if (await this.applyStewardOutcome(intake.id, outcome, gh, live)
          && (outcome.decision.action === 'merge' || outcome.decision.action === 'update_branch' || outcome.decision.action === 'start_fix')) actions++;
      } catch (error) {
        console.error('[hub2] pr steward outcome failed:', error);
      }
    }
    return actions;
  }

  /** Journal one steward outcome; returns true when a bounded action (merge,
   * branch update or fix start) was consumed. Wait/skip outcomes only refresh
   * the re-check throttle. */
  private async applyStewardOutcome(intakeId: string, outcome: StewardOutcome, gh: GitHubClient, live: PrStewardGitHub): Promise<boolean> {
    const { pr, decision } = outcome;
    const key = pr.repo.toLowerCase() + '#' + pr.number;
    const at = Math.max(Date.now(), (this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId)?.updated_at ?? 0) + 1);
    if (decision.action === 'merge' && outcome.ok) {
      let merged: PrHeadState | undefined;
      try { merged = await live.getPull(pr.repo, pr.number); } catch { merged = undefined; }
      const evidence = merged?.merged ? await this.observeStewardMerge(gh, pr, merged) : undefined;
      const digest = await sha256Hex(JSON.stringify([null, evidence ?? null]));
      this.transaction(() => {
        if (evidence) {
          this.appendEvent(intakeId, `pr-steward-merge:${intakeId}:${key}`, COMPLETION_ACTOR, 'worker_append',
            { evidence, request_digest: digest }, at);
        } else {
          this.appendEvent(intakeId, `pr-steward-merge:${intakeId}:${key}`, COMPLETION_ACTOR, 'worker_append',
            { note: `Hub PR steward merged recorded PR ${pr.pr_url} but could not observe merge evidence; run hub intake merge-check ${intakeId} --pr ${pr.pr_url}.`, request_digest: digest }, at);
        }
      });
      if (evidence) {
        this.autoAcceptMergeGateOnly(intakeId);
        await this.resolveIntakeAttention(intakeId, 'intake_closed');
      }
      this.writePrStewardMark(intakeId, key, evidence ? 'merged' : 'merge_observation_error');
      return true;
    }
    if (decision.action === 'update_branch' && outcome.ok) {
      this.transaction(() => {
        this.appendEvent(intakeId, `pr-steward-branch:${intakeId}:${key}:${at}`, COMPLETION_ACTOR, 'worker_append',
          { note: `Hub PR steward updated the branch of recorded PR ${pr.pr_url} (${decision.reason}).` }, at);
      });
      this.writePrStewardMark(intakeId, key, 'branch_updated');
      return true;
    }
    if (decision.action === 'start_fix') {
      this.transaction(() => {
        if (outcome.ok) {
          this.appendEvent(intakeId, `pr-steward-fix:${intakeId}:${key}`, COMPLETION_ACTOR, 'worker_append',
            {
              evidence: {
                kind: PR_FIX_STARTED_KIND, repo: pr.repo, number: pr.number,
                ...(outcome.session_id ? { session_id: outcome.session_id } : {}), reason: decision.reason,
              },
            }, at);
        } else {
          this.appendEvent(intakeId, `pr-steward-fix:${intakeId}:${key}:${at}`, COMPLETION_ACTOR, 'worker_append',
            { note: `Hub PR steward could not start a fix session for recorded PR ${pr.pr_url} (${decision.reason}): ${outcome.detail ?? 'unknown'}. Bounded to one attempt; the intake keeps its normal recovery path.` }, at);
        }
      });
      this.writePrStewardMark(intakeId, key, outcome.ok ? 'fix_started' : 'fix_refused');
      return true;
    }
    this.writePrStewardMark(intakeId, key, outcome.ok ? decision.action : (outcome.detail ?? 'wait'));
    return false;
  }

  /** Observe a steward-merged PR into merge_gate evidence so the gate can
   * close without a CLI run. Returns undefined when the observation is not
   * gate-valid (fail-closed: the merge itself already happened). */
  private async observeStewardMerge(gh: GitHubClient, pr: RecordedPr, pull: PrHeadState): Promise<JsonRecord | undefined> {
    try {
      const headSha = pull.head_sha;
      if (!headSha) return undefined;
      const runs = await gh.checkRuns(pr.repo, headSha);
      if (runs.rateLimited || runs.error) return undefined;
      const wf = await gh.workflowRuns(pr.repo, headSha);
      if (wf.rateLimited || wf.error) return undefined;
      const tally = tallyChecks(headSha, runs.runs ?? [], runs.statuses ?? [], runs.combinedState, wf.runs ?? []);
      const def = await gh.repoDefaultBranch(pr.repo);
      const base = pull.base_ref ?? (typeof def.branch === 'string' ? def.branch : 'main');
      const head = await gh.branchHead(pr.repo, base);
      if (!head.sha || head.rateLimited) return undefined;
      const mergeSha = pull.merge_commit_sha;
      if (!mergeSha) return undefined;
      const cmp = await gh.compare(pr.repo, mergeSha, head.sha);
      const evidence = {
        kind: 'merge_gate', repository: pr.repo, pr_url: pr.pr_url, base_ref: base,
        ...(typeof def.branch === 'string' ? { default_branch: def.branch, default_head_sha: head.sha } : {}),
        merged_at: pull.merged_at ?? new Date().toISOString(),
        head_sha: headSha, checks_head_sha: tally.checks_head_sha,
        checks_state: tally.checks_total === 0 ? 'none' : tally.checks_state,
        checks_total: tally.checks_total, checks_successful: tally.checks_successful,
        checks_pending: tally.checks_pending, checks_failed: tally.checks_failed,
        ...(tally.checks_superseded ? { checks_superseded: tally.checks_superseded } : {}),
        merge_commit_sha: mergeSha, main_head_sha: head.sha,
        merge_commit_in_main: cmp.status === 'ahead' || cmp.status === 'identical',
        checked_at: new Date().toISOString(),
      };
      return mergeEvidenceShapeError(evidence) ? undefined : evidence as unknown as JsonRecord;
    } catch {
      return undefined;
    }
  }

  /** Start the single bounded fix session for a red or conflicting recorded
   * PR, from the intake's last launch spec with a fix prompt. */
  private async startPrFixSession(intakeId: string, pr: RecordedPr, pull: PrHeadState, reason: string): Promise<FixStart> {
    const intake = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
    if (!intake || !['open', 'failed'].includes(intake.status) || !this.intakeIdle(intake.id))
      return { started: false, detail: 'intake is not startable' };
    const lastSaga = this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE intake_id=? ORDER BY created_at DESC, operation_id DESC LIMIT 1', intakeId);
    const launch = lastSaga ? this.parse(lastSaga.launch_spec_json) as JsonRecord | null : null;
    if (!lastSaga || !launch || typeof launch.workspace !== 'string' || !launch.workspace)
      return { started: false, detail: 'no prior launch to base the fix session on' };
    const actor: Actor = { id: COMPLETION_ACTOR, kind: 'agent', resource_id: intake.project, scopes: ['session:start', 'intake:read', 'project:' + intake.project] };
    const body: JsonRecord = {
      key: `pr-fix:${intakeId}:${pr.repo.toLowerCase()}#${pr.number}`, workspace: launch.workspace,
      ...(typeof launch.engine === 'string' ? { engine: launch.engine } : {}),
      ...(typeof launch.model === 'string' ? { model: launch.model } : {}),
      ...(typeof launch.effort === 'string' ? { effort: launch.effort } : {}),
      purpose: 'implement', timeout_seconds: Number(launch.timeout_seconds) || 1800,
      ...(launch.memory_mb !== undefined ? { memory_mb: launch.memory_mb } : {}),
      override_reason: 'hub_pr_steward_fix', prompt: prFixPrompt(intakeId, pr, pull, reason),
    };
    let response: Response;
    try {
      response = await this.startIntake(new Request('https://project.internal/api/intakes/' + encodeURIComponent(intakeId) + '/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) }, body: JSON.stringify(body),
      }), intakeId);
    } catch {
      return { started: false, detail: 'fix_start_uncertain' };
    }
    if (response.status === 409) return { started: false, detail: 'intake_already_assigned' };
    if (!response.ok || response.status > 202) {
      let detail = `fix_start_http_${response.status}`;
      try {
        const err = await response.json() as JsonRecord;
        if (typeof err.error === 'string') detail = err.error;
      } catch { /* keep the status detail */ }
      return { started: false, detail };
    }
    let sessionId: string | undefined;
    try {
      const result = await response.json() as JsonRecord;
      const session = result.session as JsonRecord | undefined;
      if (session && typeof session.id === 'string') sessionId = session.id;
    } catch { /* started without a parsed session id */ }
    return { started: true, ...(sessionId ? { session_id: sessionId } : {}) };
  }

  /** Best-effort per-PR steward throttle marks (the fix-once bound is event-based). */
  private prStewardMarks(intakeId: string): Record<string, { at: number; result: string }> {
    const row = this.db.one<{ v: string | null }>('SELECT final_evidence_json AS v FROM intakes WHERE id=?', intakeId);
    const evidence = this.parse(row?.v ?? '{}') as JsonRecord | null;
    const marks = evidence?.pr_steward;
    return marks && typeof marks === 'object' && !Array.isArray(marks)
      ? marks as Record<string, { at: number; result: string }> : {};
  }

  private writePrStewardMark(intakeId: string, key: string, result: string): void {
    this.transaction(() => {
      const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', intakeId);
      if (!row) return;
      const now = Date.now();
      const evidence = (this.parse(row.final_evidence_json ?? '{}') as JsonRecord | null) ?? {};
      const marks = { ...((evidence.pr_steward as JsonRecord | undefined) ?? {}), [key]: { at: now, result } };
      this.db.run('UPDATE intakes SET final_evidence_json=?,updated_at=? WHERE id=?',
        JSON.stringify({ ...evidence, pr_steward: marks }), Math.max(now, row.updated_at + 1), row.id);
    });
  }

  /** Next due sweep over merge-gate-blocked intakes whose throttle expired
   * (or that were never swept). Keeps the alarm firing while such intakes
   * exist, so the commit-landing trigger needs no CLI and no operator. */
  private landedSweepNextDeadline(): number | undefined {
    const now = Date.now();
    let due: number | undefined;
    const rows = this.db.all<IntakeRow>(`SELECT * FROM intakes WHERE status='failed' ORDER BY updated_at DESC LIMIT 100`);
    for (const row of rows) {
      if (!codeTask(this.parse(row.source_json))) continue;
      const evidence = (this.parse(row.final_evidence_json ?? '{}') as JsonRecord | null) ?? {};
      if (!this.onlyMergeBlocked(row, evidence.completion as CompletionRecord | undefined)) continue;
      const marker = readSweepMarker(row.final_evidence_json);
      const next = !marker ? now : marker.at + LANDED_SWEEP_MIN_INTERVAL_MS;
      if (next <= now) return now;
      due = due === undefined ? next : Math.min(due, next);
    }
    return due;
  }

  /** One durable retry start. The snapshot point and exclusion inputs are
   * fixed before the first attempt so every resend of the same depth is
   * byte-identical and the start idempotency key collapses duplicates. */
  private async startFailedIntakeRetry(row:FailedRetryRow,depth:number,reason:string,now:number):Promise<void>{
    const attempt=depth+1,sagaSession=row.session_id;
    const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id);
    if(!intake||intake.status!=='failed'||intake.session_id!==sagaSession)return;
    const launch=this.parse(row.launch_spec_json) as JsonRecord;
    const route=(this.parse(row.routing_json) as JsonRecord|null)??{};
    const shell=String(launch.engine??'').toLowerCase()==='shell';
    const timeout=Number(launch.timeout_seconds)||1800;
    const fixed=this.transaction(()=>{
      const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id);
      if(!current||current.status!=='failed'||current.session_id!==sagaSession)return undefined;
      const evidence=this.parse(current.final_evidence_json??'{}') as JsonRecord;
      const marker=(evidence.auto_retry as JsonRecord|undefined)??{};
      if(marker.attempt===attempt&&marker.snapshot_seq!==undefined)return marker;
      const next={...marker,attempt,snapshot_seq:this.latestSeq(row.id)};
      this.db.run("UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.auto_retry',json(?)),updated_at=? WHERE id=?",
        JSON.stringify(next),now,row.id);
      return next;
    });
    if(!fixed)return;
    // The first retry keeps the failed attempt's route (the picker may still
    // move machines); a second retry falls back to another routing policy,
    // which cannot also pin that policy's engine and model. An engine that never
    // started work (typed preflight failure, launch refusal, or launcher exit 75
    // within FAST_START_FAILURE_MS such as the Codex quota gate refusing a dead
    // credential) is never re-pinned: fail over on the first retry instead.
    const evidence=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)??{};
    const preflight=ENGINE_PREFLIGHT_FAILURES.has(String(evidence.failure_reason))||String(evidence.failure_reason)==='host_gh_auth_unavailable';
    // Only engine start faults: a workspace/request refusal keeps the pinned route.
    // Deadline/exit-124/silent ends always fail over: never burn a retry on the
    // same engine/host/model that just died with no output (intake 62f78b5d).
    const silentNoOutput=(this.parse(intake.final_evidence_json??'{}') as JsonRecord|null)===null?false:this.appendsSinceStart(intake,{session_id:sagaSession,operation_id:row.saga_operation_id} as SagaRow).length===0;
    const mustSwitchRetry=shouldSwitchRoute(reason,silentNoOutput)&&isUrgentPriority(intake.priority);
    const fastFailure=(reason!==DEADLINE_REASON||mustSwitchRetry)&&(evidence.launch_failed===true&&(evidence.failure_reason==='host_operation_failed'||evidence.failure_reason==='host_gh_auth_unavailable')
      ||isFastStartRefusal(evidence.exit_code,row.saga_created_at,row.saga_updated_at)||mustSwitchRetry);
    // An explicit model pin is never repicked: same pin on retry, or an accurate refusal.
    const pinned=!shell&&!!route.model_pin;
    const routeFallback=!pinned&&(depth>0||preflight||fastFailure||mustSwitchRetry)&&typeof route.policy_id==='string';
    const body:JsonRecord={key:`retry:${row.saga_operation_id}:${attempt}`,workspace:checkoutWorkspace(launch,mergeWorkspaceBinding(launch.workspace,(route as JsonRecord|undefined)?.workspace_binding)),
      ...(shell?{engine:'shell'}:routeFallback?{}:{engine:launch.engine,model:launch.model,...(typeof launch.effort==='string'?{effort:launch.effort}:{})}),
      ...(pinned?{model_pin:true}:{}),
      interactive:launch.interactive===true,with_goal:launch.with_goal===true,
      ...(launch.orchestrator===true?{orchestrator:true}:{}),
      purpose:launch.purpose??'implement',override_reason:'hub_failed_intake_retry',
      ...(launch.memory_mb!==undefined?{memory_mb:launch.memory_mb}:{}),
      ...(launch.intake_worktree==='detached'?{intake_worktree:'detached'}:{}),
      ...(Array.isArray(route.required_capabilities)?{required_capabilities:route.required_capabilities}:{}),
      ...(routeFallback?{exclude_policy_ids:[String(route.policy_id)]}:{}),
      ...(shell?{exclude_machine_ids:[row.saga_machine_id]}:{}),
      // A session killed at its deadline gets a fresh full deadline on the
      // successor (new admission), within the start limit; worktree/branch is
      // reused via checkoutWorkspace + preserved_work snapshot.
      timeout_seconds:reason===DEADLINE_REASON?Math.min(MAX_START_TIMEOUT_SECONDS,timeout*2):timeout};
    if(typeof launch.repository_clone_url==='string'&&body.workspace===launch.workspace)body.repository_clone_url=launch.repository_clone_url;
    const criteria=this.parse(intake.acceptance_criteria_json);
    const budget=continuationBudget({...launch,workspace:body.workspace,timeout_seconds:body.timeout_seconds,prompt:''} as JsonRecord,row.id,Array.isArray(criteria)?criteria.map(String):[],this.prOrderedWork(intake));
    body.prompt=retryPrompt(row.id,attempt,MAX_AUTO_RETRIES,sagaSession,reason,basePrompt(String(launch.prompt??''))||intake.text,
      this.continuationSnapshot(intake,Number(fixed.snapshot_seq)),budget,
      recordedPrListText(this.unmergedRecordedPrs(intake.id)));
    const actor:Actor={id:RETRY_ACTOR,kind:'agent',resource_id:row.project,
      scopes:['session:start','intake:read','project:'+row.project,...(shell||launch.managed_credential_label!==undefined?['operator:admin']:[])]};
    let outcome:{state:'started'|'superseded'|'retry'|'refused';reason?:string;detail?:string;session_id?:string};
    try{
      const response=await this.startIntake(new Request('https://project.internal/api/intakes/'+encodeURIComponent(row.id)+'/start',{
        method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify(body)}),row.id);
      const result=await response.json().catch(()=>({})) as JsonRecord;
      const detail=typeof result.detail==='string'&&result.detail.trim()?result.detail.trim():undefined;
      if(response.ok)outcome={state:'started',session_id:String((result.session as JsonRecord|undefined)?.id??'')};
      else if(result.error==='intake_already_assigned')outcome={state:'superseded',reason:'intake_already_assigned'};
      else outcome={state:response.status>=500||response.status===429?'retry':'refused',reason:String(result.error??response.status),...(detail?{detail}:{})};
    }catch(caught){outcome=caught instanceof HttpError
      ?{state:caught.status>=500||caught.status===429?'retry':'refused',reason:caught.code,...(caught.detail?{detail:caught.detail}:{})}
      :{state:'retry',reason:'retry_start_uncertain'};}
    if(outcome.state==='started'){
      this.transaction(()=>this.appendEvent(row.id,`retry:${row.saga_operation_id}:${attempt}`,RETRY_ACTOR,'task_retry_started',
        {previous_session_id:sagaSession,session_id:outcome.session_id??null,attempt,reason,route_fallback:routeFallback,
          ...(fastFailure?{fast_failure:true,failed_policy_id:typeof route.policy_id==='string'?route.policy_id:null,
            failed_machine_id:row.saga_machine_id}:{})},Date.now()));
      if(fastFailure)console.error('[hub2] INTAKE_ROUTE_FAILOVER',JSON.stringify({intake_id:row.id,previous_session_id:sagaSession,
        session_id:outcome.session_id??null,failed_policy_id:route.policy_id??null,failed_machine_id:row.saga_machine_id,
        exit_code:Number.isInteger(evidence.exit_code)?evidence.exit_code:null,reason}));
      return;
    }
    if(outcome.state==='superseded'){
      this.markRetryTerminal(row,'superseded',Date.now(),{cause:outcome.reason??'attempt_replaced'});
      return;
    }
    const tries=Number((fixed as JsonRecord).tries??0)+1,terminal=outcome.state==='refused'||tries>=MAX_RETRY_START_TRIES;
    const terminalReason=outcome.state==='refused'?'retry_start_refused':'retry_start_failed';
    this.transaction(()=>{
      const current=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',row.id);
      if(!current||current.status!=='failed'||current.session_id!==sagaSession)return;
      const next={...fixed,tries,...(terminal?{state:'terminal',reason:terminalReason}:{next_action_at:Date.now()+retryDelay(tries),last_reason:(outcome.reason??'retry_start_uncertain').slice(0,100)})};
      this.db.run("UPDATE intakes SET final_evidence_json=json_set(COALESCE(final_evidence_json,'{}'),'$.auto_retry',json(?)),updated_at=? WHERE id=?",
        JSON.stringify(next),Date.now(),row.id);
      if(terminal){
        const cause=startFailureCause(outcome.reason??terminalReason,outcome.detail)??(outcome.reason??terminalReason);
        this.appendEvent(row.id,'retry-terminal:'+sagaSession,RETRY_ACTOR,'task_retry_terminal',
          {session_id:sagaSession,state:'terminal',reason:terminalReason,last_reason:outcome.reason??null,...(cause!==(outcome.reason??terminalReason)?{detail:cause}:{}),tries},Date.now());
        this.raiseDeveloperAlert(row.id,sagaSession,outcome.state==='refused'?'retry_start_refused':'retry_start_failed',
          outcome.reason??terminalReason,this.retryDepth(row.id),Date.now(),{cause},row.id);
      }
    });
  }
  private async scheduleHasActiveSession(scheduleId:string):Promise<boolean>{
    return !!this.db.one("SELECT id FROM intakes WHERE schedule_id=? AND status IN ('queued','running') LIMIT 1",scheduleId);
  }
  private async scheduleOccurrence(record:Parameters<ProjectWorkHooks['occurrence']>[0]):Promise<{intake_id:string;session_id?:string}>{
    const parent=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',record.parent_intake_id);if(!parent)throw new Error('schedule_parent_missing');
    const actor:Actor={id:record.owner,kind:'agent',resource_id:parent.project,scopes:['session:start','intake:read','message:send','project:'+parent.project]};
    if(record.kind==='prompt'||record.kind==='wake'){
      const recipient=record.payload.recipient??(parent.session_id?'session:'+parent.session_id:null),body=record.payload.body??record.payload.prompt;
      if(typeof recipient!=='string'||typeof body!=='string'||!body.trim()||body.length>12000)throw new Error('invalid_scheduled_message');
      const response=await this.env.MAILBOXES.get(this.env.MAILBOXES.idFromName('global')).fetch('https://mailbox.internal/api/messages',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor),'x-hub2-mailbox':record.owner},body:JSON.stringify({key:record.id,recipient,body})});
      if(!response.ok)throw new Error('scheduled_message_pending');
      return {intake_id:parent.id,...(parent.session_id?{session_id:parent.session_id}:{})};
    }
    const id='scheduled:'+await sha256Hex(record.id),now=Date.now();
    this.transaction(()=>{
      this.db.run("INSERT OR IGNORE INTO intakes(id,project,title,text,acceptance_criteria_json,status,created_at,updated_at,owner_actor_id,assigned_actor_id,route_registered,route_next_action_at,parent_intake_id,schedule_id,occurrence_id,original_title,original_text,source_json) VALUES(?,?,?,?,?,'open',?,?,?,?,0,?,?,?,?,?,?,?)",id,parent.project,parent.title.slice(0,220)+' ['+record.kind+']',parent.text,parent.acceptance_criteria_json,now,now,record.owner,record.owner,now,parent.id,record.schedule_id,record.id,parent.title,parent.text,JSON.stringify({type:'schedule',schedule_id:record.schedule_id,occurrence_id:record.id,due_at:record.due_at,kind:record.kind,owner:record.owner}));
    });
    const child=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',id)!;
    if(!child.route_registered&&!await this.registerIntakeRoute(child))throw new Error('scheduled_route_pending');
    const launch=record.payload.start&&typeof record.payload.start==='object'?record.payload.start as JsonRecord:record.payload;
    if(launch.engine==='shell')actor.scopes.push('operator:admin'); // Shell schedules require operator authority at creation.
    const response=await this.startIntake(new Request('https://project.internal/api/intakes/'+encodeURIComponent(id)+'/start',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify({...launch as object,key:record.id})}),id);
    if(!response.ok)throw new Error('scheduled_start_pending');
    const result=await response.json() as {session?:{id?:string}};if(!result.session?.id)throw new Error('scheduled_session_missing');
    return {intake_id:id,session_id:result.session.id};
  }
  /** Running, Hub-controlled task attempts the progress watchdog may recover.
   * Shell, canary and scheduled sessions are exempt. */
  private watchdogCandidates():Array<{saga:SagaRow;intake:IntakeRow;startedAt:number}>{
    const rows=this.db.all<SagaRow>(`SELECT s.* FROM dispatch_sagas s JOIN intakes i ON i.id=s.intake_id AND i.session_id=s.session_id
      WHERE s.state='running' AND i.status='running' AND i.schedule_id IS NULL ORDER BY s.created_at,s.operation_id LIMIT 50`);
    const out:Array<{saga:SagaRow;intake:IntakeRow;startedAt:number}>=[];
    for(const saga of rows){
      if(!this.completionControlled(saga))continue;
      const launch=(this.parse(saga.launch_spec_json) as JsonRecord|null)??{};
      if(launch.engine==='shell'||launch.start_canary===true)continue;
      const intake=this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?',saga.intake_id);if(!intake)continue;
      const startedAt=this.db.one<{at:number}>('SELECT at FROM intake_events WHERE task_id=? AND event_key=?',intake.id,`started:${saga.attempt_operation_id}:${saga.epoch}`)?.at;
      if(startedAt===undefined)continue;
      out.push({saga,intake,startedAt});
    }
    return out;
  }

  private watchdogNextDeadline():number|undefined{
    let due:number|undefined;
    for(const {saga,startedAt} of this.watchdogCandidates()){
      const at=Math.max(startedAt+SILENT_NO_PROGRESS_MS,this.watchdogNext.get(saga.attempt_operation_id)??0);
      if(due===undefined||at<due)due=at;
    }
    return due;
  }

  /** Session progress inside the silent window: its own intake events (notes,
   * evidence, blockers, merge records) and its wake heartbeats. */
  private recentProgress(intake:IntakeRow,saga:SagaRow,since:number):number{
    return this.db.one<{n:number}>(`SELECT COUNT(*) AS n FROM intake_events WHERE task_id=? AND at>=?
      AND (actor_id=? OR (kind IN ('session_wake_updated','session_wake_missed') AND json_extract(body_json,'$.session_id')=?))`,
      intake.id,since,'session:'+saga.session_id,saga.session_id)?.n??0;
  }

  /** Progress watchdog (intake 85929613, t4302u): a running session with no
   * progress for SILENT_NO_PROGRESS_MS is recovered early with a switched route
   * instead of burning the full native deadline. The machine stops it only when
   * the host also reports no native activity (output, heartbeats, git) for the
   * same window, so a working session is never killed. */
  private async runProgressWatchdog(now:number):Promise<void>{
    const live=new Set<string>();
    for(const {saga,intake,startedAt} of this.watchdogCandidates()){
      live.add(saga.attempt_operation_id);
      if(now<Math.max(startedAt+SILENT_NO_PROGRESS_MS,this.watchdogNext.get(saga.attempt_operation_id)??0))continue;
      const markerKey=`progress-watchdog:${saga.attempt_operation_id}:${saga.epoch}`;
      if(this.db.one('SELECT 1 FROM intake_events WHERE task_id=? AND event_key=?',intake.id,markerKey)){
        this.watchdogNext.set(saga.attempt_operation_id,now+WATCHDOG_RECHECK_MS);continue;
      }
      this.watchdogNext.set(saga.attempt_operation_id,now+WATCHDOG_RECHECK_MS);
      if(!shouldEarlyRecover(this.recentProgress(intake,saga,now-SILENT_NO_PROGRESS_MS),now-startedAt))continue;
      let result:JsonRecord={};
      try{
        const response=await this.env.MACHINES.get(this.env.MACHINES.idFromName(saga.machine_id)).fetch('https://machine.internal/_internal/progress-stop',{
          method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({session_id:saga.session_id,epoch:saga.epoch,attempt_operation_id:saga.attempt_operation_id})});
        result=response.ok?await response.json() as JsonRecord:{};
      }catch(caught){console.error('[hub2] progress watchdog check failed',saga.session_id,caught instanceof Error?caught.message:'');continue;}
      if(result.stalled===true&&result.stopped!==true){
        // Registered sessions are watched, never stopped: record the stall once for the operator.
        const stallKey=`registered-stall:${saga.attempt_operation_id}:${saga.epoch}`;
        if(!this.db.one('SELECT 1 FROM intake_events WHERE task_id=? AND event_key=?',intake.id,stallKey))
          this.transaction(()=>this.appendEvent(intake.id,stallKey,COMPLETION_ACTOR,'registered_session_stalled',{
            session_id:saga.session_id,machine_id:saga.machine_id,silent_ms:SILENT_NO_PROGRESS_MS,last_activity_at:result.last_activity_at??null,
            note:'Registered (externally launched) session shows no progress; Hub watches it but never stops it.'},now));
        continue;
      }
      if(result.stopped!==true)continue;
      this.transaction(()=>this.appendEvent(intake.id,markerKey,COMPLETION_ACTOR,'session_no_progress_stop',{
        session_id:saga.session_id,machine_id:saga.machine_id,reason:NO_PROGRESS_REASON,silent_ms:SILENT_NO_PROGRESS_MS,
        last_activity_at:result.last_activity_at??null,started_at:startedAt},now));
      console.error('[hub2] SESSION_NO_PROGRESS_STOP',JSON.stringify({intake_id:intake.id,session_id:saga.session_id,machine_id:saga.machine_id}));
    }
    for(const key of this.watchdogNext.keys())if(!live.has(key))this.watchdogNext.delete(key);
  }

  private sagaByAttempt(attempt:string):SagaRow|undefined{
    const split=attempt.lastIndexOf(':');if(split<1)return;
    const row=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',attempt.slice(0,split));return row?.attempt_operation_id===attempt?row:undefined;
  }

  private async scheduleNext(): Promise<void> {
    const deadlines = [
      this.db.one<{ due: number }>('SELECT next_action_at AS due FROM dispatch_sagas WHERE due=1 ORDER BY next_action_at,operation_id LIMIT 1')?.due,
      this.db.one<{ due: number }>('SELECT route_next_action_at AS due FROM intakes WHERE route_registered=0 ORDER BY route_next_action_at,id LIMIT 1')?.due,
      this.work.nextDeadline() ?? undefined,
      this.completionNextDeadline(),
      this.standingRoleGraceNextDeadline(),
      this.failedRetryNextDeadline(),
      this.landedSweepNextDeadline(),
      this.unmergedSweepNextDeadline(),
      this.watchdogNextDeadline(),
      this.operatorStepNextDeadline(),
    ].filter((value): value is number => typeof value === 'number' && Number.isSafeInteger(value));
    const due = deadlines.length ? Math.min(...deadlines) : null;
    this.db.alarmOperation();
    const current = await this.ctx.storage.getAlarm();
    if (due !== null) {
      if (current !== due) { this.db.alarmOperation(); await this.ctx.storage.setAlarm(due); }
    } else if (current !== null) {
      this.db.alarmOperation();
      await this.ctx.storage.deleteAlarm();
    }
  }

  private transaction<T>(callback:()=>T):T{
    if(this.pendingSequences)throw new Error('nested_project_transaction');
    const pending=new Map<string,number>();this.pendingSequences=pending;
    try{
      const result=this.db.transaction(this.ctx,callback);
      for(const [id,seq] of pending){this.eventSequences.delete(id);this.eventSequences.set(id,seq);}
      while(this.eventSequences.size>256)this.eventSequences.delete(this.eventSequences.keys().next().value!);
      return result;
    }finally{this.pendingSequences=undefined;}
  }

  private appendEvent(taskId: string, eventKey: string, actorId: string, kind: string, body: JsonRecord, at: number) {
    const exists = this.db.one('SELECT event_key FROM intake_events WHERE event_key = ?', eventKey);
    if (exists) return;
    const prior=this.pendingSequences?.get(taskId)??this.eventSequences.get(taskId);
    const seq=prior!==undefined?prior+1:Number(this.db.one<{ next: number }>('SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM intake_events WHERE task_id = ?', taskId)?.next || 1);
    this.db.run('INSERT INTO intake_events(task_id, seq, event_key, actor_id, kind, body_json, at) VALUES (?, ?, ?, ?, ?, ?, ?)',
      taskId, seq, eventKey, actorId, kind, JSON.stringify(body), at);
    if(!this.pendingSequences)throw new Error('event_requires_transaction');
    this.pendingSequences.set(taskId,seq);
  }

  private idempotencyKey(request: Request, body: JsonRecord): string | undefined {
    const value = request.headers.get('idempotency-key') || body.key;
    return typeof value === 'string' && /^[A-Za-z0-9_.:-]{1,160}$/.test(value) ? value : undefined;
  }

  private idempotent(scope: string, key: string, digest: string): JsonRecord | Response | undefined {
    const row = this.db.one<{ request_digest: string; response_json: string }>('SELECT request_digest, response_json FROM idempotency WHERE scope=? AND request_key=?', scope, key);
    if (!row) return undefined;
    if (row.request_digest !== digest) return error('idempotency_conflict', 409);
    try { return JSON.parse(row.response_json) as JsonRecord; } catch { return error('idempotency_result_unavailable', 503); }
  }

  /** Context snapshots live in the existing event journal, preserving rollback schema compatibility. */
  private intakeContext(id: string): JsonRecord {
    const event = this.db.one<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='intake_context_updated' ORDER BY seq DESC LIMIT 1", id);
    return event ? this.parse(event.body_json) as JsonRecord : Object.fromEntries(INTAKE_CONTEXT_FIELDS.map(field=>[field,null]));
  }

  private acRevision(source: JsonRecord | null | undefined): number {
    const raw = source?.ac_revision;
    return typeof raw === 'number' && Number.isInteger(raw) && raw >= 1 ? raw : 1;
  }

  private acAmendments(intakeId: string): JsonRecord[] {
    const rows = this.db.all<{ seq: number; actor_id: string; body_json: string; at: number }>(
      "SELECT seq, actor_id, body_json, at FROM intake_events WHERE task_id = ? AND kind = 'intake_amended' ORDER BY seq ASC LIMIT 100",
      intakeId,
    );
    return rows.map(row => {
      const body = (this.parse(row.body_json) as JsonRecord | null) ?? {};
      return {
        seq: row.seq,
        revision: typeof body.revision === 'number' ? body.revision : null,
        at: row.at,
        actor_id: row.actor_id,
        added_criteria: Array.isArray(body.added_criteria) ? body.added_criteria : [],
        ...(typeof body.note === 'string' && body.note ? { note: body.note } : {}),
        ...(body.provenance && typeof body.provenance === 'object' ? { provenance: body.provenance } : {}),
      };
    });
  }

  private viewIntake(row: IntakeRow): JsonRecord {
    const saga = row.session_id ? this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE session_id = ?', row.session_id) : undefined;
    const source = this.parse(row.source_json) as JsonRecord | null;
    const step = operatorStepOf(source);
    const evidence = (this.parse(row.final_evidence_json ?? '{}') as JsonRecord | null) ?? {};
    const verificationState = (evidence.completion as { verification?: { state?: string } } | undefined)?.verification?.state ?? null;
    const phase = operatorPhase({
      status: row.status, hasStep: !!step, stepDone: step?.state === 'done', verificationState,
    });
    return {
      id: row.id, project: row.project, title: row.title, text: row.text,
      ...this.intakeContext(row.id),
      acceptance_criteria: this.parse(row.acceptance_criteria_json),
      ac_revision: this.acRevision(source),
      ac_amendments: this.acAmendments(row.id),
      status: row.status,
      assigned_machine_id: row.assigned_machine_id, session_id: row.session_id,
      linked_sessions: this.sessionLinks.links(row.id),
      dispatch: saga ? this.sagaView(saga, row.status) : undefined,
      priority:row.priority??2,promoted_at:this.promotedAt(row),original_ask:{title:row.original_title??row.title,text:row.original_text??row.text},provenance:source,parent_intake_id:row.parent_intake_id??null,schedule_id:row.schedule_id??null,occurrence_id:row.occurrence_id??null,final_evidence: this.parse(row.final_evidence_json), created_at: row.created_at, updated_at: row.updated_at,
      ...(step ? { operator_step: step, operator_phase: phase } : {}),
    };
  }

  private sagaView(saga: SagaRow, intakeStatus?: string): JsonRecord {
    const picker=normalizeStartPickerEvidence((this.parse(saga.routing_json) as JsonRecord|null)?.picker);
    const state=saga.state==='complete'&&intakeStatus&&!['completed-awaiting-review','accepted'].includes(intakeStatus)?'failed':saga.state;
    return {
      id: saga.session_id, operation_id: saga.operation_id, attempt_operation_id: saga.attempt_operation_id, intake_id: saga.intake_id,
      machine_id: saga.machine_id, epoch: saga.epoch, state, native_id: saga.native_id,
      attempt: saga.attempt, next_action_at: saga.next_action_at,
      picker,policy_id:picker?.policy_id??null,policy_version:picker?.policy_version??null,
      ...(() => {
        const launch = this.parse(saga.launch_spec_json) as JsonRecord | null;
        return launch ? { engine: launch.engine, model: launch.model, effort: launch.effort ?? null,
          ...(launch.managed_credential_label?{managed_credential_label:launch.managed_credential_label}:{}),
          workspace:boundWorkspace(launch,this.workspaceBinding(saga)),requested_workspace:launch.workspace,
          route: [launch.engine, launch.model, launch.effort ?? 'default'].join('/') } : {};
      })(),
    };
  }

  private async startResponse(saga:SagaRow,status:number):Promise<Response>{
    const session=this.sagaView(saga);
    if (['pending_machine','staged','offered','claimed','admitted','running'].includes(saga.state)) {
      session.state='pending';
      session.dispatch_state=saga.state;
    }
    if (saga.state==='running') {
      // The project receipt tracks native binding. MachineDO owns activity proof.
      const query=new URLSearchParams({id:saga.session_id,operation_id:saga.attempt_operation_id,epoch:String(saga.epoch)});
      const machine=this.env.MACHINES.get(this.env.MACHINES.idFromName(saga.machine_id));
      const response=await machine.fetch('https://machine.internal/_internal/session-startup?'+query).catch(()=>null);
      if (response?.ok) {
        const startup=await response.json() as JsonRecord;
        delete session.dispatch_state;
        Object.assign(session,startup);
      }
    }
    return json({session,picker:session.picker},status);
  }

  private workspaceBinding(saga:SagaRow,incoming?:unknown):WorkspaceBinding|undefined {
    const launch=this.parse(saga.launch_spec_json) as JsonRecord;
    const route=this.parse(saga.routing_json) as JsonRecord|null;
    return mergeWorkspaceBinding(launch.workspace,route?.workspace_binding,incoming);
  }

  /** Existing receipt transactions pin metadata without rewriting the request. */
  private pinWorkspaceBinding(saga:SagaRow,binding:WorkspaceBinding|undefined):void {
    if(!binding)return;
    const current=this.db.one<SagaRow>('SELECT * FROM dispatch_sagas WHERE operation_id=?',saga.operation_id);
    if(!current||current.session_id!==saga.session_id||current.machine_id!==saga.machine_id
      ||current.attempt_operation_id!==saga.attempt_operation_id||current.epoch!==saga.epoch)
      throw new HttpError('workspace_binding_fence_changed',409);
    const accepted=this.workspaceBinding(current,binding);
    const route=this.parse(current.routing_json) as JsonRecord|null;
    this.db.run('UPDATE dispatch_sagas SET routing_json=? WHERE operation_id=?',
      JSON.stringify({...route,workspace_binding:accepted}),saga.operation_id);
  }

  private parse(value: unknown): unknown {
    try { return JSON.parse(String(value ?? 'null')); } catch { return null; }
  }

  private canProject(actor: ReturnType<typeof actorFrom>, project: string, scope: string): boolean {
    if (!actor || !project) return false;
    if (hasScope(actor, 'operator:admin') || actor.scopes.includes('*')) return true;
    return hasScope(actor, scope) && (actor.resource_id === project || hasScope(actor, `project:${project}`));
  }

  private canCreateIntake(actor: ReturnType<typeof actorFrom>, project: string): boolean {
    if (this.canProject(actor, project, 'intake:write')) return true;
    if (!actor || actor.kind !== 'agent' || !actor.id.startsWith('session:') || !actor.resource_id || !hasScope(actor, 'intake:create')) return false;
    return hasScope(actor, `worker_project:${project}`) || (hasScope(actor, 'session:list') && hasScope(actor, 'repos:write'));
  }

  private canStartIntake(actor: ReturnType<typeof actorFrom>, intake: IntakeRow): boolean {
    if (this.canProject(actor, intake.project, 'session:start')) return true;
    if (!actor || actor.kind !== 'agent' || !actor.id.startsWith('session:') || !hasScope(actor, 'session:start')) return false;
    const projectAllowed = hasScope(actor, `worker_project:${intake.project}`) || (hasScope(actor, 'session:list') && hasScope(actor, 'repos:write'));
    if (!projectAllowed) return false;
    if (actor.resource_id === intake.id) return false;
    // Intake 4b6f6d3f AC5: a least-privilege worker token (session:start without
    // session:list) may only start a true child of its own intake, never an
    // intake it merely created. Orchestrators keep the broader owner-or-child rule.
    if (!hasScope(actor, 'session:list') && !hasScope(actor, 'operator:admin'))
      return !!actor.resource_id && intake.parent_intake_id === actor.resource_id;
    return intake.owner_actor_id === actor.id || (!!actor.resource_id && intake.parent_intake_id === actor.resource_id);
  }

  /**
   * An orchestrator session may append notes/evidence to its linked intake's child intakes
   * and to intakes it created.
   */
  private isOrchestratorChild(actor: ReturnType<typeof actorFrom>, intake: IntakeRow): boolean {
    if (!actor || actor.kind !== 'agent' || !actor.id.startsWith('session:') || !hasScope(actor, 'session:list')) return false;
    return intake.owner_actor_id === actor.id || (!!actor.resource_id && intake.parent_intake_id === actor.resource_id);
  }

  /**
   * A worker session started for a child intake may read and append to that child's parent intake
   * (fix-on-failure children report back to the work that spawned them). Nothing broader: no list,
   * no siblings, no grandparents.
   */
  private isWorkerParent(actor: ReturnType<typeof actorFrom>, intake: IntakeRow): boolean {
    if (!actor || actor.kind !== 'agent' || !actor.id.startsWith('session:') || !actor.resource_id || actor.resource_id === intake.id) return false;
    const own = this.db.one<{ parent_intake_id: string | null }>('SELECT parent_intake_id FROM intakes WHERE id=?', actor.resource_id);
    return !!own?.parent_intake_id && own.parent_intake_id === intake.id;
  }

  /** Resolve short intake refs: bound worker sessions see their own parent, children, and owned intakes; operators/project callers resolve any unique prefix in this project. */
  private resolveIntakeRef(actor: ReturnType<typeof actorFrom>, ref: string): string {
    if (ref.length < 6 || this.db.one('SELECT id FROM intakes WHERE id=?', ref)) return ref;
    if (actor?.kind === 'agent' && actor.id.startsWith('session:') && actor.resource_id) {
      const own = this.db.one<{ parent_intake_id: string | null }>('SELECT parent_intake_id FROM intakes WHERE id=?', actor.resource_id);
      if (own?.parent_intake_id?.startsWith(ref)) return own.parent_intake_id;
      const children = this.db.all<{ id: string }>(
        'SELECT id FROM intakes WHERE (parent_intake_id=? OR owner_actor_id=?) AND id>=? AND id<? ORDER BY id LIMIT 2',
        actor.resource_id, actor.id, ref, ref + '\uffff',
      );
      if (children.length > 1) throw new HttpError('ambiguous_prefix', 409, `intake id prefix ${ref} matches several intakes; pass the full id`);
      return children.length === 1 ? children[0].id : ref;
    }
    const rows = this.db.all<{ id: string }>('SELECT id FROM intakes WHERE id>=? AND id<? ORDER BY id LIMIT 2', ref, ref + '\uffff');
    if (rows.length > 1) throw new HttpError('ambiguous_prefix', 409, `intake id prefix ${ref} matches several intakes; pass the full id`);
    return rows.length === 1 ? rows[0].id : ref;
  }

  /** Resolve and validate parent_intake_id within this project, rejecting missing, ambiguous, self, or cyclic links. */
  private resolveParentIntakeId(childId: string, raw: string | null): string | null | Response {
    if (raw === null) return null;
    const ref = raw.trim();
    const exact = this.db.one<{ id: string }>('SELECT id FROM intakes WHERE id=?', ref);
    let parentId: string;
    if (exact) {
      parentId = exact.id;
    } else {
      const rows = this.db.all<{ id: string }>('SELECT id FROM intakes WHERE id>=? AND id<? ORDER BY id LIMIT 2', ref, ref + '\uffff');
      if (rows.length > 1) return error('ambiguous_prefix', 409, `parent_intake_id prefix ${ref} matches several intakes; pass the full id`);
      if (!rows.length) return error('parent_intake_not_found', 404, `parent intake ${ref} was not found in this project`);
      parentId = rows[0].id;
    }
    if (parentId === childId) return error('parent_intake_self', 409, 'an intake cannot be its own parent');
    const seen = new Set<string>([childId]);
    let cur: string | null = parentId;
    for (let depth = 0; cur && depth < 64; depth++) {
      if (seen.has(cur)) return error('parent_intake_cycle', 409, `${parentId} is already a descendant of ${childId}`);
      seen.add(cur);
      cur = this.db.one<{ parent_intake_id: string | null }>('SELECT parent_intake_id FROM intakes WHERE id=?', cur)?.parent_intake_id ?? null;
    }
    return parentId;
  }

  private intakeReadDenied(intake: IntakeRow): Response {
    return forbiddenScope('intake:read', `read of intake ${intake.id} needs intake:read with project:${intake.project}, the intake's own or child-intake worker session, or operator:admin`);
  }

  /**
   * Edge-only check (worker.ts) for a bound worker session reading a session or intake that is not
   * its own. The original ask can cite evidence. For an intake read, original acceptance criteria
   * and operator amendments can also cite evidence. A reference is a full id or 8-hex prefix. Read-only:
   * the edge forwards exactly one GET with an actor scoped to that one object. Each first grant per
   * target is audited on the reader's intake; refusals are typed and name the operator command.
   */
  private async evidenceRead(request: Request): Promise<Response> {
    const b = await bodyObject(request, 4096);
    const kind = b.kind, target = b.target_id, actorId = b.actor_id, own = b.intake_id;
    if (!['intake','session'].includes(String(kind)) || typeof target !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(target)
      || typeof actorId !== 'string' || !/^session:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(actorId) || typeof own !== 'string' || !boundedString(own, 180))
      return error('invalid_evidence_read', 400);
    // A refusal echoes only the caller's own reference: an uncited target's full id is never disclosed.
    const shown = typeof b.ref === 'string' && /^[0-9a-f-]{6,36}$/.test(b.ref) && target.startsWith(b.ref) ? b.ref : target.slice(0, 8);
    const command = `hub ${kind === 'session' ? 'sessions show' : 'intake history'} ${shown}`;
    const refuse = (reason: string, why: string) => json({
      error: 'evidence_not_referenced', reason, missing_scope: 'intake:read', operator_command: command,
      detail: `${kind} ${shown} is outside this worker's intake (missing scope intake:read): ${why}; ask an operator to run \`${command}\` and append the facts to your intake`,
    }, 403);
    const row = this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', own);
    if (!row) return refuse('own_intake_not_in_project', 'evidence reads are limited to the worker\'s own project');
    // The text's author decides, not the row owner: a schedule occurrence copies its parent's text,
    // so the parent's author must also be a requester.
    const parent = row.schedule_id && row.parent_intake_id ? this.db.one<IntakeRow>('SELECT * FROM intakes WHERE id=?', row.parent_intake_id) : undefined;
    const authors = [row.owner_actor_id, ...(row.schedule_id ? [parent?.owner_actor_id] : [])];
    const requesterAuthored = authors.every(a => a && !a.startsWith('session:'));
    const citation = (text:string) => evidenceReferences(text).find(ref => target.startsWith(ref));
    let reference = requesterAuthored ? citation(`${row.original_title ?? row.title}\n${row.original_text ?? row.text}`) : undefined;
    if (!reference && kind==='intake') {
      if (requesterAuthored) {
        const created = this.db.one<{body_json:string}>("SELECT body_json FROM intake_events WHERE task_id=? AND kind='created' ORDER BY seq LIMIT 1",row.id);
        const criteria = created && (this.parse(created.body_json) as JsonRecord|null)?.acceptance_criteria;
        reference = citation(JSON.stringify(criteria ?? []));
      }
      if (!reference) {
        const amendments = this.db.all<{note:string|null;criteria:string|null}>(`SELECT json_extract(body_json,'$.note') AS note,
          json_extract(body_json,'$.added_criteria') AS criteria FROM intake_events
          WHERE task_id=? AND kind='intake_amended' AND json_extract(body_json,'$.provenance.actor_kind')='operator'
          ORDER BY seq DESC LIMIT 100`,row.id);
        reference = amendments.map(a => citation(`${a.note ?? ''}\n${a.criteria ?? ''}`)).find(Boolean);
      }
    }
    if (!reference && !requesterAuthored)
      return refuse('intake_authored_by_worker', kind==='intake'?'a worker-authored citation needs an operator amendment':'only a requester-authored intake grants session evidence reads');
    if (!reference) return refuse('not_referenced', kind==='intake'?'the original ask, original criteria and operator amendments do not cite it':'the intake text does not name it');
    this.transaction(() => this.appendEvent(row.id, `intake:${row.id}:evidence_read:${kind}:${target}`, actorId, 'evidence_read',
      { kind: kind as string, target_id: target, reference, read_only: true }, Date.now()));
    return json({ granted: true, kind, target_id: target, reference });
  }

  private canReadIntake(actor: ReturnType<typeof actorFrom>, intake: IntakeRow): boolean {
    if (this.canProject(actor, intake.project, 'intake:read')) return true;
    if (!actor || !hasScope(actor, 'intake:read')) return false;
    if (actor.resource_id === intake.id) return true;
    return actor.kind === 'agent' && actor.id.startsWith('session:')
      && (intake.owner_actor_id === actor.id || (!!actor.resource_id && intake.parent_intake_id === actor.resource_id));
  }


}

/** Per-criterion bound: long verbatim requester wording must fit as AC1; the whole request body stays bounded at 16 KiB. */
export const ACCEPTANCE_CRITERION_MAX_CHARS = 6000;
export const ACCEPTANCE_CRITERIA_MAX_COUNT = 32;

/** Validate criteria and name the exact failing check instead of a generic "required". */
function criteriaError(value: unknown): Response | null {
  if (!Array.isArray(value) || value.length < 1) return error('acceptance_criteria_required', 400, 'at least one acceptance criterion is required');
  if (value.length > ACCEPTANCE_CRITERIA_MAX_COUNT) return error('acceptance_criteria_too_many', 400, `${value.length} criteria; max ${ACCEPTANCE_CRITERIA_MAX_COUNT}`);
  for (let index = 0; index < value.length; index++) {
    const item = value[index];
    if (typeof item !== 'string' || !item.trim()) return error('acceptance_criterion_empty', 400, `criterion ${index + 1} must be non-empty text`);
    if (item.length > ACCEPTANCE_CRITERION_MAX_CHARS) return error('acceptance_criterion_too_long', 400, `criterion ${index + 1} is ${item.length} characters; max ${ACCEPTANCE_CRITERION_MAX_CHARS} per criterion (16 KiB per request)`);
    if (index > 0 && !T_ID_CITATION.test(item)) return error('acceptance_criterion_missing_t_id', 400, `criterion ${index + 1} (AC${index + 1}) cites no requester t-id (a token like t3416u); only AC1 is exempt: ${item.trim().slice(0, 160)}`);
  }
  return null;
}

/** A t-id citation is a token like t3416u: t + digits + optional letter, not embedded in a longer word. */
const T_ID_CITATION = /(?<![A-Za-z0-9])t\d+[a-z]?(?![A-Za-z0-9])/i;

/** Session/intake ids an intake's text names as evidence: full ids or 8-hex short ids (bounded). */
export function evidenceReferences(text: string): string[] {
  const found = new Set<string>();
  for (const m of text.toLowerCase().matchAll(/(?<![0-9a-z])([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{8})(?![0-9a-z])/g)) {
    found.add(m[1]);
    if (found.size >= 64) break;
  }
  return [...found];
}

/** CLI/MCP clients send criteria as one text block; store one criterion per non-empty line. */
function normalizeCriteria(body: Record<string, unknown>): void {
  if (typeof body.acceptance_criteria !== 'string') return;
  body.acceptance_criteria = body.acceptance_criteria
    .split('\n').map(line => line.replace(/^\s*(?:[-*]|\d+[.)])\s+/, '').trim()).filter(Boolean);
}
