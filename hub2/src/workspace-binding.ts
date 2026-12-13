import {HttpError} from './http';
import type {JsonRecord} from './types';

/** Host-authenticated resolution metadata, never part of the immutable request. */
export type WorkspaceBinding = {
  version: 1;
  requested_workspace: string;
  resolved_workspace: string;
};

export const WORKSPACE_BINDING_FIELD = '_hub_workspace_binding';
export const WORKSPACE_REPAIR_FIELD = '_hub_workspace_repair_pending';
export const WORKSPACE_RECOVERY_TURN_FIELD = '_hub_workspace_recovery_turn';

function absolute(value:string):boolean {
  // These are target-host strings. Never resolve them on the server filesystem.
  return value.startsWith('/') || /^[A-Za-z]:[\\/]/.test(value) || /^\\\\[^\\]+\\[^\\]+/.test(value);
}

function normalizeWindowsDrivePath(value:string):string|null {
  if(!/^[A-Za-z]:[\\/]/.test(value))return null;
  const slash=value.replace(/\//g,'\\');
  const trimmed=slash.length>3?slash.replace(/\\+$/,''):slash;
  return trimmed[0].toUpperCase()+trimmed.slice(1);
}

function sameAbsolutePath(requested:string,resolved:string):boolean {
  if(resolved===requested)return true;
  const reqWin=normalizeWindowsDrivePath(requested),resWin=normalizeWindowsDrivePath(resolved);
  return reqWin!==null&&resWin!==null&&reqWin===resWin;
}

const HUB_WORKTREE_NAME = /^(?:[a-f0-9]{64}|detached-[a-f0-9]{24})$/;

// Host-authenticated redirection of an absolute enrolled checkout is limited
// to the deterministic intake-worktree namespace beneath that checkout.
function intakeWorktree(requested:string,resolved:string):boolean {
  const winReq=normalizeWindowsDrivePath(requested);
  const base=winReq??requested;
  const separator=winReq!==null||requested.includes('\\')?'\\':'/';
  const prefix=base.replace(/[\\/]+$/,'')+separator+'.local'+separator+'hub-worktrees'+separator;
  const target=winReq!==null?(normalizeWindowsDrivePath(resolved)??resolved):resolved;
  return target.startsWith(prefix)&&HUB_WORKTREE_NAME.test(target.slice(prefix.length));
}

// A retained intake branch or detached worktree stays checked out beneath an
// enrolled checkout: `<any absolute checkout>/.local/hub-worktrees/<64-hex|detached-24-hex>`.
function retainedIntakeWorktree(resolved:string):boolean {
  const parts=resolved.split(/[\\/]/);
  const marker=parts.length-3;
  return marker>=2&&parts[marker]==='.local'&&parts[marker+1]==='hub-worktrees'&&HUB_WORKTREE_NAME.test(parts[marker+2])
    &&!parts.slice(0,marker).includes('..')&&!parts.slice(0,marker).includes('.');
}

function validate(requested:unknown,value:unknown):WorkspaceBinding {
  const binding=value as Partial<WorkspaceBinding>|null;
  if(typeof requested!=='string'||!binding||typeof binding!=='object'||Array.isArray(binding)
    ||Object.keys(binding).length!==3||binding.version!==1||binding.requested_workspace!==requested
    ||typeof binding.resolved_workspace!=='string'||binding.resolved_workspace.length>1024
    ||/[\u0000-\u001f]/.test(binding.resolved_workspace)||!absolute(binding.resolved_workspace)
    ||(!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(requested)&&!sameAbsolutePath(requested,binding.resolved_workspace)
      && !intakeWorktree(requested,binding.resolved_workspace)&&!retainedIntakeWorktree(binding.resolved_workspace))) {
    throw new HttpError('invalid_workspace_binding',409);
  }
  return {version:1,requested_workspace:requested,resolved_workspace:binding.resolved_workspace};
}

export function mergeWorkspaceBinding(requested:unknown,stored:unknown,incoming?:unknown):WorkspaceBinding|undefined {
  const prior=stored===undefined?undefined:validate(requested,stored);
  if(incoming===undefined)return prior;
  const next=validate(requested,incoming);
  if(prior&&prior.resolved_workspace!==next.resolved_workspace)throw new HttpError('workspace_binding_conflict',409);
  return prior??next;
}

export function boundWorkspace(launch:JsonRecord,stored:unknown=launch[WORKSPACE_BINDING_FIELD]):unknown {
  return mergeWorkspaceBinding(launch.workspace,stored)?.resolved_workspace??launch.workspace;
}

/** Strip one or more trailing `.local/hub-worktrees/<64-hex|detached-24-hex>`
 * layers from an absolute path, returning the parent checkout path. Paths that
 * are not Hub worktrees (including workspace labels) are returned unchanged. */
export function unwrapHubWorktreePath(value:string):string {
  const sep=value.includes('\\')?'\\':'/';
  let current=value.length>3?value.replace(/[\\/]+$/,''):value;
  if(!retainedIntakeWorktree(current))return value;
  while(retainedIntakeWorktree(current)){
    const next=current.split(/[\\/]/).slice(0,-3).join(sep);
    if(!next||next===current)break;
    current=next;
  }
  return current;
}

/** When a bound workspace is an ephemeral `.local/hub-worktrees/<64-hex>` or
 * `.local/hub-worktrees/detached-<24-hex>` worktree (including legacy nested
 * worktrees) beneath an absolute checkout, continuations and verifiers target
 * that parent checkout so a cleaned-up worktree never fails with
 * `workspace_unavailable`: `implement` recreates a fresh worktree and `review`
 * inspects the checkout directly. */
export function checkoutWorkspace(launch:JsonRecord,stored:unknown=launch[WORKSPACE_BINDING_FIELD]):unknown {
  const bound=boundWorkspace(launch,stored);
  if(typeof bound!=='string')return bound;
  return unwrapHubWorktreePath(bound);
}
