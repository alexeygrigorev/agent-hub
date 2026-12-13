// Hub P3 (intake 998228e4): sessions record opened PRs, a Hub steward
// shepherds them to merged, and completion claims wait for merged PRs.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdirSync,mkdtempSync,rmSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {NodeSqlStorage,NodeDurableStorage} from '../node/sqlite-storage.ts';
import {ProjectDO} from '../src/project-do';
import {ControlDO} from '../src/control-do';
import {
  PR_OPENED_KIND, decidePrAction, livePrStewardGitHub, prClaimRefusal, prFixPrompt, prFixStarted,
  prOpenedShapeError, prUrl, recordedPrListText, recordedPrs, stewardPass, unmergedPrs,
  type PrHeadState, type PrStewardGitHub,
} from '../src/pr-steward';
import {CONTRACT_MARKER,completionContract,continuationPrompt,retryPrompt} from '../src/task-completion';

const admin={id:'human:pr-steward-owner',kind:'operator',scopes:['operator:admin']};
const candidates=[
  {id:'sol-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex-private',weight:1,capabilities:[],enabled:true},
  {id:'luna-route',engine:'codex',model:'gpt-6.1-luna',effort:'max',account_id:'codex-private',weight:1,capabilities:[],enabled:false},
];
const AC=['Feature works for the requester','PR merged with green CI (t1)'];

function fixture(routes=candidates){
  const parent=resolve('.local/tmp');mkdirSync(parent,{recursive:true});
  const directory=mkdtempSync(join(parent,'pr-steward-')),file=join(directory,'project.sqlite');
  const controlSql=new NodeSqlStorage(join(directory,'control.sqlite'));
  let control:ControlDO,sql:NodeSqlStorage,project:ProjectDO;
  const reservations:any[]=[],mail:any[]=[];
  const namespace=(handle:(id:string,request:Request)=>Promise<Response>)=>({idFromName:(id:string)=>id,
    get:(id:string)=>({fetch:(input:string|Request,init?:RequestInit)=>handle(id,input instanceof Request?input:new Request(input,init))})});
  const env:any={
    CONTROL:namespace(async(_id,r)=>{
      const path=new URL(r.url).pathname;
      if(path==='/_internal/picker/draw')return control.fetch(r);
      if(path==='/_routing-policy')return Response.json({version:1,candidates:routes});
      return Response.json({registered:true,accepted:true});
    }),
    MACHINES:namespace(async(id,r)=>{
      const path=new URL(r.url).pathname;
      if(path==='/_internal/routing')return Response.json({machine_id:id,os:'linux',connected:true,engines:['codex'],capabilities:['headless'],unhealthy_engines:[]});
      if(path==='/_internal/workspace-preflight')return Response.json({checked:false});
      if(path==='/_internal/reserve'){const body=await r.json() as any;reservations.push(body);return Response.json({state:'staged',epoch:body.attempt+1});}
      return Response.json({state:'offered'});
    }),
    ACCOUNTS:namespace(async(_id: string)=>Response.json({account:{enabled:true,min_remaining:0},credential_usable:true,credential_status:'ready',quota:{remaining:80,captured_at:Date.now(),valid_until:Date.now()+900000},fresh:true,hosts:['h1']})),
    MAILBOXES:namespace(async(_id,r)=>{
      const body=await r.json() as any;
      mail.push(body);return Response.json({message:{id:'message-'+mail.length}},{status:201});
    }),
  };
  control=new ControlDO({storage:new NodeDurableStorage(controlSql),blockConcurrencyWhile:(callback:any)=>Promise.resolve().then(callback)} as any,env);
  const open=()=>{sql=new NodeSqlStorage(file);project=new ProjectDO({id:{toString:()=>'PROJECTS/org/steward'},storage:new NodeDurableStorage(sql),
    blockConcurrencyWhile:(callback:any)=>Promise.resolve().then(callback)} as any,env);};
  open();
  const call=(path:string,method='GET',body?:unknown,actor:object=admin,headers:Record<string,string>={})=>project.fetch(new Request('https://project.test'+path,{method,
    headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor),...headers},...(body===undefined?{}:{body:JSON.stringify(body)})}));
  const db=()=>(project as any).db;
  return {call,reservations,db,close(){sql.close();controlSql.close();rmSync(directory,{recursive:true});}};
}
type F=ReturnType<typeof fixture>;
const json=async(r:Response)=>await r.json() as any;

async function createIntake(f:F,key:string){
  const r=await f.call('/api/intakes?project=org/steward','POST',{key,title:'Ship the requested feature',text:'Implement the requested feature end to end. Open a PR for the fix.',acceptance_criteria:AC,code_task:true});
  assert.equal(r.status,201,await r.clone().text());return (await json(r)).intake.id as string;
}
const intakeRow=(f:F,id:string)=>f.db().one('SELECT * FROM intakes WHERE id=?',id);
const sessionActor=(id:string,sessionId:string)=>({id:'session:'+sessionId,kind:'agent',resource_id:id,scopes:['intake:append']});
async function run(f:F,id:string){
  const saga=f.db().one('SELECT * FROM dispatch_sagas WHERE intake_id=? AND session_id=?',id,intakeRow(f,id)?.session_id)
    ??f.db().one('SELECT * FROM dispatch_sagas WHERE intake_id=? ORDER BY created_at,operation_id',id);
  const native=crypto.randomUUID();
  f.db().run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",saga.operation_id);
  const binding={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:native};
  const started=await f.call('/_internal/started','POST',binding);
  assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
  return binding;
}
const start=(f:F,id:string,key:string)=>f.call('/api/intakes/'+id+'/start','POST',{key,workspace:'/srv/work/feature',prompt:'Implement the requested feature end to end.',timeout_seconds:1800});

test('pr_opened shape validation accepts the contract record and rejects junk',()=>{
  const good={kind:PR_OPENED_KIND,session_id:'s-1',repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/7'};
  assert.equal(prOpenedShapeError(good),undefined);
  assert.equal(prOpenedShapeError({kind:PR_OPENED_KIND,repo:'org/steward',number:7}),undefined);
  assert.ok(prOpenedShapeError({kind:PR_OPENED_KIND,repo:'not a repo',number:7}));
  assert.ok(prOpenedShapeError({kind:PR_OPENED_KIND,repo:'org/steward',number:0}));
  assert.ok(prOpenedShapeError({kind:PR_OPENED_KIND,repo:'org/steward',number:7,pr_url:'https://github.com/other/repo/pull/7'}));
  assert.ok(prOpenedShapeError({kind:PR_OPENED_KIND,repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/8'}));
  assert.ok(prOpenedShapeError({kind:'task_complete'}));
  assert.equal(prUrl('org/steward',7),'https://github.com/org/steward/pull/7');
});

test('recorded PRs dedupe newest-wins and unmerged tracks merged merge_gate evidence',()=>{
  const ev=[
    {kind:PR_OPENED_KIND,repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/7?x=1'},
    {kind:PR_OPENED_KIND,repo:'org/steward',number:9},
    {kind:'task_complete',session_id:'s'},
    {kind:PR_OPENED_KIND,repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/7'},
  ];
  const recorded=recordedPrs(ev);
  assert.deepEqual(recorded.map(p=>[p.repo,p.number,p.pr_url]),[
    ['org/steward',7,'https://github.com/org/steward/pull/7'],
    ['org/steward',9,'https://github.com/org/steward/pull/9'],
  ]);
  const merges=[{kind:'merge_gate',repository:'org/steward',pr_url:'https://github.com/org/steward/pull/7',merged_at:'2026-12-12T00:00:00.000Z'}];
  assert.deepEqual(unmergedPrs(recorded,merges).map(p=>p.number),[9]);
  assert.deepEqual(unmergedPrs(recorded,[]).map(p=>p.number),[7,9]);
  assert.equal(prFixStarted(ev,'org/steward',7),false);
  assert.equal(prFixStarted([{kind:'pr_fix_session_started',repo:'org/steward',number:7}],'org/steward',7),true);
  const refusal=prClaimRefusal(unmergedPrs(recorded,[]));
  assert.match(refusal,/pull\/7/);assert.match(refusal,/merge-check/);
  assert.equal(recordedPrListText([]),'');
  assert.match(recordedPrListText(unmergedPrs(recorded,[])),/pull\/7/);
});

test('steward decisions: merge green, update behind, fix red once, wait pending, skip live session',()=>{
  const green:PrHeadState={state:'open',merged:false,mergeable:true,mergeable_state:'clean',checks_state:'success'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:green}).action,'merge');
  assert.equal(decidePrAction({sessionAlive:true,fixStarted:false,pull:green}).action,'skip');
  const behind:PrHeadState={state:'open',merged:false,mergeable:true,mergeable_state:'behind',checks_state:'success',behind_by:3};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:behind}).action,'update_branch');
  const red:PrHeadState={state:'open',merged:false,mergeable:true,mergeable_state:'unstable',checks_state:'failure'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:red}).action,'start_fix');
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:true,pull:red}).action,'skip');
  const conflict:PrHeadState={state:'open',merged:false,mergeable:false,mergeable_state:'dirty',checks_state:'success'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:conflict}).action,'start_fix');
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:true,pull:conflict}).action,'skip');
  const pending:PrHeadState={state:'open',merged:false,mergeable:null,checks_state:'pending'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:pending}).action,'wait');
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:{state:'closed',merged:true}}).action,'skip');
  const blocked:PrHeadState={state:'open',merged:false,mergeable:false,mergeable_state:'blocked',checks_state:'success'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:blocked}).action,'wait');
  const noCi:PrHeadState={state:'open',merged:false,mergeable:true,mergeable_state:'clean',checks_state:'none'};
  assert.equal(decidePrAction({sessionAlive:false,fixStarted:false,pull:noCi}).action,'merge');
});

function fakeGithub(pulls:Record<string,PrHeadState>):PrStewardGitHub&{merged:number[];updated:string[]}{
  const calls={merged:[] as number[],updated:[] as string[]};
  return {...calls,
    getPull:async(repo,number)=>{
      const pull=pulls[repo+'#'+number];
      if(!pull)throw new Error('not found');
      return pull;
    },
    mergePull:async(_repo,number)=>{calls.merged.push(number);return {merged:true,merge_commit_sha:'d'.repeat(40)};},
    updateBranch:async(repo,number)=>{calls.updated.push(repo+'#'+number);return {updated:true};},
  };
}

test('steward pass merges green, updates behind, and starts at most one fix session',async()=>{
  const gh=fakeGithub({
    'org/steward#7':{state:'open',merged:false,mergeable:true,mergeable_state:'clean',checks_state:'success',head_sha:'a'.repeat(40)},
    'org/steward#8':{state:'open',merged:false,mergeable:true,mergeable_state:'behind',checks_state:'success',head_sha:'b'.repeat(40)},
    'org/steward#9':{state:'open',merged:false,mergeable:false,mergeable_state:'dirty',checks_state:'failure',head_sha:'c'.repeat(40)},
  });
  const prs=[
    {repo:'org/steward',number:7,pr_url:prUrl('org/steward',7),seq:1},
    {repo:'org/steward',number:8,pr_url:prUrl('org/steward',8),seq:2},
    {repo:'org/steward',number:9,pr_url:prUrl('org/steward',9),seq:3},
  ];
  let fixes=0;const fixed:string[]=[];
  const startFix=async(pr:{repo:string;number:number},_pull:PrHeadState,_reason:string)=>{
    fixes++;fixed.push(pr.repo+'#'+pr.number);return {started:true,session_id:'fix-session'};
  };
  const first=await stewardPass({prs,sessionAlive:false,fixStarted:()=>false,github:gh,startFix});
  assert.deepEqual(first.map(o=>o.decision.action),['merge','update_branch','start_fix']);
  assert.ok(first.every(o=>o.ok));
  assert.deepEqual(gh.merged,[7]);assert.deepEqual(gh.updated,['org/steward#8']);assert.equal(fixes,1);
  // Second pass with the fix marker set starts no further fix session.
  const second=await stewardPass({prs,sessionAlive:false,fixStarted:pr=>pr.number===9,github:gh,startFix});
  assert.equal(second.find(o=>o.pr.number===9)?.decision.action,'skip');
  assert.equal(fixes,1,'bounded to one fix session per PR');
});

test('steward pass waits on pending checks and skips with a live session',async()=>{
  const gh=fakeGithub({'org/steward#7':{state:'open',merged:false,mergeable:null,checks_state:'pending'}});
  const prs=[{repo:'org/steward',number:7,pr_url:prUrl('org/steward',7),seq:1}];
  const waiting=await stewardPass({prs,sessionAlive:false,fixStarted:()=>false,github:gh,startFix:async()=>({started:false,detail:'nope'})});
  assert.equal(waiting[0].decision.action,'wait');assert.deepEqual(gh.merged,[]);
  const green=fakeGithub({'org/steward#7':{state:'open',merged:false,mergeable:true,mergeable_state:'clean',checks_state:'success'}});
  const skipped=await stewardPass({prs,sessionAlive:true,fixStarted:()=>false,github:green,startFix:async()=>({started:true})});
  assert.equal(skipped[0].decision.action,'skip');assert.deepEqual(green.merged,[]);
});

test('completion contract tells sessions to record opened PRs',()=>{
  const plain=completionContract('intake-1','session-1',['Only criterion (t3235u)'],5000);
  assert.doesNotMatch(plain,/"kind":"pr_opened"/,'direct-to-main work pays no PR bytes');
  const contract=completionContract('intake-1','session-1',['Only criterion (t3235u)'],5000,1,undefined,true);
  assert.match(contract,new RegExp(CONTRACT_MARKER.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')));
  assert.match(contract,/"kind":"pr_opened"/);
  assert.match(contract,/never open a second pr/i);
  assert.match(contract,/refused while any recorded PR is unmerged/);
});

test('continuation and retry prompts list recorded open PRs',()=>{
  const line='https://github.com/org/steward/pull/7 (org/steward#7)';
  const prompt=continuationPrompt('intake-1',1,'s','exit_without_completion_claim','Original',undefined,8192,line);
  assert.match(prompt,/do not open duplicates/);assert.ok(prompt.includes(line));
  const bare=continuationPrompt('intake-1',1,'s','exit_without_completion_claim','Original');
  assert.doesNotMatch(bare,/do not open duplicates/);
  const retry=retryPrompt('intake-1',1,2,'s','exit_1','Original',undefined,8192,line);
  assert.ok(retry.includes(line));
});

test('fix prompt names the intake, PR and reason without ordering a new PR',()=>{
  const pull:PrHeadState={state:'open',merged:false,mergeable:false,mergeable_state:'dirty',checks_state:'failure'};
  const prompt=prFixPrompt('intake-1',{repo:'org/steward',number:7,pr_url:prUrl('org/steward',7),seq:1},pull,'checks are red');
  assert.ok(prompt.includes('intake-1'));assert.ok(prompt.includes('pull/7'));assert.ok(prompt.includes('checks are red'));
  assert.match(prompt,/do NOT open a new pull request/i);
});

test('pr_opened is stored per intake and malformed records are refused',async()=>{
  const f=fixture();
  try{
    const id=await createIntake(f,'pr-record');
    assert.equal((await start(f,id,'start')).status,201);
    const binding=await run(f,id);
    const actor=sessionActor(id,binding.session_id);
    const good={kind:PR_OPENED_KIND,session_id:binding.session_id,repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/7'};
    const recorded=await f.call('/api/intakes/'+id+'/append','POST',{key:'pr-7',evidence:good},actor);
    assert.equal(recorded.status,201,await recorded.clone().text());
    const dup=await f.call('/api/intakes/'+id+'/append','POST',{key:'pr-7',evidence:good},actor);
    assert.equal(dup.status,200);
    assert.equal((await json(dup)).duplicate,true);
    const bad=await f.call('/api/intakes/'+id+'/append','POST',{key:'pr-bad',evidence:{kind:PR_OPENED_KIND,repo:'nope',number:7}},actor);
    assert.equal(bad.status,400);assert.equal((await json(bad)).error,'invalid_pr_opened');
    const foreign=await f.call('/api/intakes/'+id+'/append','POST',{key:'pr-foreign',evidence:{...good,session_id:'other-session'}},actor);
    assert.equal(foreign.status,403);
    const state=await json(await f.call('/api/intakes/'+id+'/merge-state'));
    assert.deepEqual(state.recorded_prs,[{repo:'org/steward',number:7,pr_url:'https://github.com/org/steward/pull/7',merged:false}]);
  }finally{f.close();}
});

test('a completion claim while a recorded PR is unmerged is refused with a clear reason',async()=>{
  const f=fixture();
  try{
    const id=await createIntake(f,'pr-refuse');
    assert.equal((await start(f,id,'start')).status,201);
    const binding=await run(f,id);
    const actor=sessionActor(id,binding.session_id);
    const pr={kind:PR_OPENED_KIND,session_id:binding.session_id,repo:'org/steward',number:9,pr_url:'https://github.com/org/steward/pull/9'};
    assert.equal((await f.call('/api/intakes/'+id+'/append','POST',{key:'pr-9',evidence:pr},actor)).status,201);
    const acceptance=AC.map(()=>({status:'met',proof:'commit abc123, CI run 42 green'}));
    const claim=await f.call('/api/intakes/'+id+'/events','POST',{key:'claim-1',event:{
      kind:'task_complete',session_id:binding.session_id,summary:'Done.',acceptance}},actor);
    assert.equal(claim.status,409,await claim.clone().text());
    const refused=await json(claim);
    assert.equal(refused.error,'pr_not_merged');
    assert.match(refused.detail,/pull\/9/);
    const finish=await f.call('/api/intakes/'+id+'/finished','POST',{key:'finish-1',kind:'session_finished',
      session_id:binding.session_id,summary:'Done.',acceptance},actor);
    assert.equal(finish.status,409);
    assert.equal((await json(finish)).error,'pr_not_merged');
    // Recording the merge releases the claim.
    const proof={kind:'merge_gate',repository:'org/steward',pr_url:'https://github.com/org/steward/pull/9',base_ref:'main',
      merged_at:'2026-12-12T10:00:00.000Z',head_sha:'a'.repeat(40),checks_head_sha:'a'.repeat(40),checks_state:'success',
      checks_total:2,checks_successful:2,checks_pending:0,checks_failed:0,merge_commit_sha:'b'.repeat(40),
      main_head_sha:'c'.repeat(40),merge_commit_in_main:true,checked_at:'2026-12-12T10:01:00.000Z'};
    const adminAppend=await f.call('/api/intakes/'+id+'/merge-evidence','POST',{key:'merge-9',evidence:proof});
    assert.equal(adminAppend.status,201,await adminAppend.clone().text());
    const released=await f.call('/api/intakes/'+id+'/events','POST',{key:'claim-2',event:{
      kind:'task_complete',session_id:binding.session_id,summary:'Done.',acceptance}},actor);
    assert.equal(released.status,201,await released.clone().text());
    const state=await json(await f.call('/api/intakes/'+id+'/merge-state'));
    assert.deepEqual(state.recorded_prs,[{repo:'org/steward',number:9,pr_url:'https://github.com/org/steward/pull/9',merged:true}]);
  }finally{f.close();}
});
