import test from 'node:test';
import assert from 'node:assert/strict';
import {mergeWorkspaceBinding,boundWorkspace,checkoutWorkspace,unwrapHubWorktreePath} from '../src/workspace-binding';

test('host can bind a label or absolute checkout to its intake worktree and keep continuation binding',()=>{
 for(const requested of ['agent-hub','/work/agent-hub','C:\\work\\agent-hub']){
  const resolved=requested.startsWith('C:')?requested+'\\.local\\hub-worktrees\\'+'a'.repeat(64):'/work/agent-hub/.local/hub-worktrees/'+'a'.repeat(64);
  const binding={version:1,requested_workspace:requested,resolved_workspace:resolved};
  assert.deepEqual(mergeWorkspaceBinding(requested,undefined,binding),binding);
  assert.equal(boundWorkspace({workspace:requested},binding),resolved);
  assert.throws(()=>mergeWorkspaceBinding(requested,binding,{...binding,resolved_workspace:resolved.replace(/a{64}$/,'b'.repeat(64))}),/workspace_binding_conflict/);
 }
});
test('absolute worktree redirection refuses arbitrary paths, traversal and malformed intake names',()=>{
 for(const resolved of ['/foreign','/work/repo/.local/hub-worktrees/../foreign','/work/repo/.local/hub-worktrees/'+ 'a'.repeat(63),'/work/repo/.local/hub-worktrees/'+ 'a'.repeat(64)+'/child'])
  assert.throws(()=>mergeWorkspaceBinding('/work/repo',undefined,{version:1,requested_workspace:'/work/repo',resolved_workspace:resolved}),/invalid_workspace_binding/);
});
test('a retained intake worktree created under another enrolled checkout stays a valid binding',()=>{
 const resolved='/work/preview-wrap/.local/hub-worktrees/'+'9'.repeat(64);
 const binding={version:1,requested_workspace:'/work/newsletter',resolved_workspace:resolved};
 assert.deepEqual(mergeWorkspaceBinding('/work/newsletter',undefined,binding),binding);
 assert.equal(boundWorkspace({workspace:'/work/newsletter'},binding),resolved);
 for(const bad of ['/work/x/../y/.local/hub-worktrees/'+'9'.repeat(64),'/.local/hub-worktrees/'+'9'.repeat(64),'/work/x/.local/other/'+'9'.repeat(64),'/work/x/.local/hub-worktrees/'+'G'.repeat(64)])
  assert.throws(()=>mergeWorkspaceBinding('/work/newsletter',undefined,{...binding,resolved_workspace:bad}),/invalid_workspace_binding/);
});

test('checkoutWorkspace unwraps ephemeral intake worktrees to their parent checkout while keeping other bindings',()=>{
 const digest='c'.repeat(64);
 const detached='detached-'+'1'.repeat(24);
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:'/work/repo/.local/hub-worktrees/'+digest}),'/work/repo');
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:'C:\\work\\repo\\.local\\hub-worktrees\\'+digest}),'C:\\work\\repo');
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:'/work/repo/.local/hub-worktrees/'+detached}),'/work/repo');
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:'C:\\work\\repo\\.local\\hub-worktrees\\'+detached}),'C:\\work\\repo');
 // Legacy nested worktrees (intake worktree created inside a detached worktree) unwrap all the way to the parent checkout.
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:`/work/repo/.local/hub-worktrees/${detached}/.local/hub-worktrees/${digest}`}),'/work/repo');
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:`C:\\work\\repo\\.local\\hub-worktrees\\${detached}\\.local\\hub-worktrees\\${digest}`}),'C:\\work\\repo');
 assert.equal(checkoutWorkspace({workspace:'repo-label'},{version:1,requested_workspace:'repo-label',resolved_workspace:'/srv/accepted-worktree'}),'/srv/accepted-worktree');
 // Absolute checkouts can bind directly to a detached worktree as well.
 const detachedBinding={version:1,requested_workspace:'/work/repo',resolved_workspace:'/work/repo/.local/hub-worktrees/'+detached};
 assert.deepEqual(mergeWorkspaceBinding('/work/repo',undefined,detachedBinding),detachedBinding);
 assert.equal(checkoutWorkspace({workspace:'/work/repo'},detachedBinding),'/work/repo');
});

test('forward-slash Windows requested paths bind cleanly to backslash resolved paths and worktrees',()=>{
 const requested='C:/Users/User/git/research-dump';
 const resolved='C:\\Users\\User\\git\\research-dump';
 const binding={version:1,requested_workspace:requested,resolved_workspace:resolved};
 assert.deepEqual(mergeWorkspaceBinding(requested,undefined,binding),binding);
 assert.equal(boundWorkspace({workspace:requested},binding),resolved);

 const digest='d'.repeat(64);
 const wt={version:1,requested_workspace:requested,resolved_workspace:resolved+'\\.local\\hub-worktrees\\'+digest};
 assert.deepEqual(mergeWorkspaceBinding(requested,undefined,wt),wt);
 assert.equal(checkoutWorkspace({workspace:requested},wt),resolved);
});

test('unwrapHubWorktreePath strips trailing Hub worktree layers including trailing slashes and leaves other paths intact',()=>{
 const digest='2'.repeat(64);
 const detached='detached-'+'3'.repeat(24);
 assert.equal(unwrapHubWorktreePath(`/home/alexey/git/app/.local/hub-worktrees/${digest}`),'/home/alexey/git/app');
 assert.equal(unwrapHubWorktreePath(`/home/alexey/git/app/.local/hub-worktrees/${digest}/`),'/home/alexey/git/app');
 assert.equal(unwrapHubWorktreePath(`C:\\work\\app\\.local\\hub-worktrees\\${digest}\\`),'C:\\work\\app');
 assert.equal(unwrapHubWorktreePath(`/home/alexey/git/app/.local/hub-worktrees/${detached}/.local/hub-worktrees/${digest}`),'/home/alexey/git/app');
 assert.equal(unwrapHubWorktreePath('/home/alexey/git/app'),'/home/alexey/git/app');
 assert.equal(unwrapHubWorktreePath('/home/alexey/git/app/'),'/home/alexey/git/app/');
 assert.equal(unwrapHubWorktreePath('repo-label'),'repo-label');
 assert.equal(unwrapHubWorktreePath(`/work/x/../y/.local/hub-worktrees/${digest}`),`/work/x/../y/.local/hub-worktrees/${digest}`);
});
