import {ControlDO} from '../src/control-do';
import {MachineDO} from '../src/machine-do';
import {test} from 'node:test';import assert from 'node:assert/strict';import {DatabaseSync} from 'node:sqlite';import {ProjectDO} from '../src/project-do';
import {COMPLETION_ACTOR,RETRY_ACTOR} from '../src/task-completion';

test('legacy continue records context and assign dispatches once with the current version', async () => {
  const f = fixture({modelCandidates: scopedModels});
  const task = await intake(f, 'continue-and-assign');
  const path = '/api/intakes/' + task.id;
  const continued = await f.call(path + '/continue', 'POST', {key: 'continue', expected_version: task.updated_at});
  assert.equal(continued.status, 200);
  const context = await body(continued);
  assert.equal(context.session_started, false);
  assert.equal(f.sql.prepare('SELECT count(*) AS count FROM dispatch_sagas').get()?.count, 0);
  const assignment = {key: 'assign', expected_version: task.updated_at, session: {workspace: '/owned/scope', mode: 'headless'}};
  const stale = await f.call(path + '/assign', 'POST', assignment);
  assert.equal(stale.status, 409);
  assert.equal((await body(stale)).error, 'intake_version_conflict');
  assignment.expected_version = context.task.control.version;
  const started = await f.call(path + '/assign', 'POST', assignment);
  assert.equal(started.status, 201, JSON.stringify(await started.clone().json()));
  const receipt = await body(started);
  assert.equal(receipt.assigned_session.hub_session_id, receipt.session.id);
  const replay = await f.call(path + '/assign', 'POST', assignment);
  assert.equal(replay.status, 200);
  assert.equal((await body(replay)).session.id, receipt.session.id);
  assert.equal(f.sql.prepare('SELECT count(*) AS count FROM dispatch_sagas').get()?.count, 1);
});
const admin={id:'human:admin',kind:'operator',scopes:['operator:admin']};
function fixture(options:{hostOs?:string;realMachineRouting?:boolean;machineEngines?:string[];machineCapabilities?:string[];modelCandidates?:any[];accountHosts?:Record<string,string[]>;connected?:boolean;lostReleaseFailures?:number;machineFetch?:(request:Request)=>Promise<Response>;lostDrawResponse?:boolean;schemaMode?:string;denyCapacity?:boolean|number;routeOwners?:Record<string,string>;projectFetch?:(request:Request)=>Promise<Response>;lostCapResponse?:boolean;codexQuota?:number|null;claudeQuota?:number}={}){const sql=new DatabaseSync(':memory:');let alarm:any=null;const storageValues=new Map<string,unknown>(),ctx:any={id:{toString:()=> 'synthetic-project'},storage:{sql:{exec(q:string,...a:any[]){const p=sql.prepare(q);const rows=p.columns().length?p.all(...a):(p.run(...a),[]);return{toArray:()=>rows};}},transactionSync(fn:any){sql.exec('BEGIN');try{const r=fn();sql.exec('COMMIT');return r;}catch(e){sql.exec('ROLLBACK');throw e;}},async getAlarm(){return alarm;},async setAlarm(at:number){alarm=at;},async deleteAlarm(){alarm=null;},async get(key:string){return storageValues.get(key);},async put(key:string,value:unknown){storageValues.set(key,value);},async delete(key:string){return storageValues.delete(key);}},blockConcurrencyWhile:(f:any)=>Promise.resolve(f())};
 const collectorSql=new DatabaseSync(':memory:');
 const collectorContext:any={...ctx,storage:{...ctx.storage,sql:{exec(q:string,...a:any[]){const statement=collectorSql.prepare(q);const rows=statement.columns().length?statement.all(...a):(statement.run(...a),[]);return{toArray:()=>rows};}},transactionSync(fn:any){collectorSql.exec('BEGIN');try{const result=fn();collectorSql.exec('COMMIT');return result;}catch(error){collectorSql.exec('ROLLBACK');throw error;}}}};
 let control:ControlDO;let loseDraw=options.lostDrawResponse,loseCap=options.lostCapResponse;
 let capacityDenials=options.denyCapacity===true?Infinity:typeof options.denyCapacity==='number'?options.denyCapacity:0;
 const routes:any[]=[],machineCalls:string[]=[],accountCalls:string[]=[],capReleases:any[]=[];
 let remainingReleaseFailures=options.lostReleaseFailures??0;
 const requestOf=(input:string|Request,init?:RequestInit)=>input instanceof Request?input:new Request(input,init);
 const CONTROL={idFromName:(id:any)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{const request=requestOf(input,init),path=new URL(request.url).pathname;const value=request.method==='GET'?{}:await request.clone().json();routes.push(value);if(path==='/_internal/session-cap/check'&&options.lostCapResponse){const response=await control.fetch(request);if(loseCap&&response.ok){loseCap=false;throw new Error('synthetic_crash_after_capacity_reservation');}return response;}if(path==='/_internal/session-cap/check'&&capacityDenials>0){capacityDenials--;return Response.json({error:'active_session_limit'},{status:429});}if(path==='/_internal/picker/draw'){const response=await control.fetch(request);if(loseDraw&&response.ok){loseDraw=false;throw new Error('synthetic_lost_draw_response');}return response;}if(path.startsWith('/_internal/shell-grants/')||path==='/api/shell-grants'){return control.fetch(request);}if(path==='/_internal/session-cap/release'){capReleases.push(value);if(remainingReleaseFailures>0){remainingReleaseFailures--;return Response.json({error:'unavailable'},{status:503});}}if(path.startsWith('/api/routes/intake/')&&options.routeOwners){const id=decodeURIComponent(path.slice(19));const owner=options.routeOwners[id];return owner?Response.json({route:{kind:'intake',id,owner,resource_id:owner,bound_intake_id:null}}):Response.json({error:'route_not_found'},{status:404});}if(path==='/_routing-policy')return Response.json({version:1,candidates:options.modelCandidates||[]});if(path==='/api/directory')return Response.json({items:[{id:'h1'}],next:null});return Response.json({registered:true,accepted:true});}})};
 const MACHINES={idFromName:(id:any)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{const request=requestOf(input,init);const path=new URL(request.url).pathname;machineCalls.push(path);if(options.machineFetch&&(path!=='/_internal/routing'||options.realMachineRouting))return options.machineFetch(request);if(path==='/_internal/routing')return Response.json({machine_id:'h1',os:options.hostOs??'linux',connected:options.connected??true,engines:options.machineEngines??['codex','claude','shell'],capabilities:options.machineCapabilities||['headless','interactive']});return Response.json(path.endsWith('/reserve')?{state:'staged',epoch:1}:{state:'offered'});}})};
 const unused={idFromName:(id:any)=>id,get:()=>({fetch:async()=>Response.json({ok:true})})};
 const ACCOUNTS={idFromName:(id:any)=>id,get:(id:string)=>({fetch:async(input:string|Request)=>{const path=new URL(input instanceof Request?input.url:input).pathname;accountCalls.push(path);return Response.json({account:{enabled:true},quota:id==='codex'&&options.codexQuota===null?null:{remaining:id==='codex'?options.codexQuota??90:id==='claude'?options.claudeQuota??70:70,captured_at:Date.now(),valid_until:Date.now()+900000},fresh:true,hosts:options.accountHosts?.[id]||['h1'],credential_usable:false});}})};
 const PROJECTS=options.projectFetch?{idFromName:(id:any)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>options.projectFetch!(requestOf(input,init))})}:unused;
 const env:any={CONTROL,PROJECTS,MACHINES,ACCOUNTS,MAILBOXES:unused,HUB2_SCHEMA_MIGRATIONS:options.schemaMode};
 control=new ControlDO(collectorContext,env);
 let project=new ProjectDO(ctx,env);const call=(p:string,m='GET',b?:unknown,a:any=admin)=>project.fetch(new Request('https://p.test'+p,{method:m,headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(a)},...(b===undefined?{}:{body:JSON.stringify(b)})}));return{sql,collectorSql,control,get project(){return project;},restart:()=>project=new ProjectDO(ctx,env),routes,machineCalls,accountCalls,capReleases,call,getAlarm:()=>alarm,storageValues};}
const body=async(r:Response)=>await r.json() as any;
async function intake(f:ReturnType<typeof fixture>,key='task'){const result=await f.call('/api/intakes?project=org/a','POST',{key,title:'Original task',text:'Original requested behavior',acceptance_criteria:['Actual result']});assert.equal(result.status,201);return(await body(result)).intake;}

const scopedModels=[
 {id:'opus-route',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1e6,capabilities:[],enabled:true},
 {id:'sonnet-renamed-route',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
];
const sonnetConstraint={models_by_engine:{claude:['sonnet']},efforts:['medium','unspecified']};

test('operator constraints persist across restart; descendants intersect and unrelated global picks remain unchanged',async()=>{
 const f=fixture({modelCandidates:scopedModels}),random=Math.random;Math.random=()=>0;
 try{
  const rootResponse=await f.call('/api/intakes?project=org/a','POST',{
   key:'constrained-root',title:'Root',text:'Keep semantic route restrictions',acceptance_criteria:['Result'],model_constraints:sonnetConstraint});
  assert.equal(rootResponse.status,201);
  const root=(await body(rootResponse)).intake;
  assert.deepEqual(root.provenance.model_constraints,sonnetConstraint);
  const childResponse=await f.call('/api/intakes?project=org/a','POST',{
   key:'constrained-child',title:'Child',text:'Cannot widen its parent',acceptance_criteria:['Result'],parent_intake_id:root.id,
   model_constraints:{models_by_engine:{claude:['opus','sonnet']}}});
  assert.equal(childResponse.status,201);const child=(await body(childResponse)).intake;
  f.restart();
  assert.equal((await f.call('/api/intakes/'+child.id,'PATCH',{key:'clear-child-only',model_constraints:null})).status,200);
  const started=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'scoped-start',workspace:'/owned/scope'});
  assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any;
  assert.equal(JSON.parse(saga.launch_spec_json).model,'sonnet');
  assert.deepEqual(JSON.parse(saga.routing_json).model_constraint_sources,[{intake_id:root.id,constraint:sonnetConstraint}]);
  const unrelated=await intake(f,'unrelated');
  assert.equal((await f.call('/api/intakes/'+unrelated.id+'/start','POST',{key:'global-start',workspace:'/owned/scope'})).status,201);
  assert.equal(JSON.parse((f.sql.prepare('SELECT launch_spec_json FROM dispatch_sagas WHERE intake_id=?').get(unrelated.id) as any).launch_spec_json).model,'opus');
  const read=(await body(await f.call('/api/intakes/'+root.id))).intake;
  const changed=await f.call('/api/intakes/'+root.id,'PATCH',{key:'both-metadata',expected_updated_at:read.updated_at,
   code_task:false,model_constraints:{models_by_engine:{claude:['sonnet']}}});
  assert.equal(changed.status,200);const source=(await body(changed)).intake.provenance;
  assert.equal(source.code_task,false);assert.deepEqual(source.model_constraints,{models_by_engine:{claude:['sonnet']}});
 }finally{Math.random=random;}
});

test('a parent intake in another project is read from its owner project; a truly missing ancestor still refuses',async()=>{
 // Reproduces 695e560a: a cross-project worker files a child whose implicit parent is its own intake in another project.
 const other=fixture({modelCandidates:scopedModels});
 const parentResponse=await other.call('/api/intakes?project=org/b','POST',{key:'other-parent',title:'Parent elsewhere',text:'Lives in org/b',acceptance_criteria:['Result'],model_constraints:sonnetConstraint});
 assert.equal(parentResponse.status,201);const parent=(await body(parentResponse)).intake;
 other.sql.prepare("UPDATE intakes SET status='failed' WHERE id=?").run(parent.id);
 const projectCalls:string[]=[];
 const f=fixture({modelCandidates:scopedModels,routeOwners:{[parent.id]:'org/b'},projectFetch:async request=>{projectCalls.push(new URL(request.url).pathname);return other.project.fetch(request);}});
 const random=Math.random;Math.random=()=>0;
 try{
  const child=await intake(f,'cross-project-child');
  f.sql.prepare('UPDATE intakes SET parent_intake_id=? WHERE id=?').run(parent.id,child.id);
  const started=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'cross-project-start',workspace:'/owned/scope'});
  assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
  assert.deepEqual(projectCalls,['/_internal/model-constraint-ancestor/'+parent.id]);
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any;
  assert.equal(JSON.parse(saga.launch_spec_json).model,'sonnet');
  assert.deepEqual(JSON.parse(saga.routing_json).model_constraint_sources,[{intake_id:parent.id,constraint:sonnetConstraint}]);
  const orphan=await intake(f,'orphan-child');
  f.sql.prepare('UPDATE intakes SET parent_intake_id=? WHERE id=?').run('00000000-0000-4000-8000-000000000000',orphan.id);
  const refused=await f.call('/api/intakes/'+orphan.id+'/start','POST',{key:'orphan-start',workspace:'/owned/scope'});
  assert.equal(refused.status,409);assert.equal((await body(refused)).error,'intake_model_constraints_ancestor_missing');
 }finally{Math.random=random;}
});

test('cross-project child without parent constraints starts cleanly and registers the parent pointer (t3271u)',async()=>{
 const other=fixture({modelCandidates:scopedModels});
 const parentResponse=await other.call('/api/intakes?project=org/b','POST',{key:'other-parent-plain',title:'Parent elsewhere',text:'Lives in org/b',acceptance_criteria:['Result']});
 assert.equal(parentResponse.status,201);const parent=(await body(parentResponse)).intake;
 const f=fixture({modelCandidates:scopedModels,routeOwners:{[parent.id]:'org/b'},projectFetch:async request=>other.project.fetch(request)});
 const random=Math.random;Math.random=()=>0;
 try{
  const child=await intake(f,'cross-project-plain-child');
  f.sql.prepare('UPDATE intakes SET parent_intake_id=? WHERE id=?').run(parent.id,child.id);
  const started=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'cross-plain-start',workspace:'/owned/scope'});
  assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any;
  assert.deepEqual(JSON.parse(saga.routing_json).model_constraint_sources??[],[]);
  const regs=f.routes.filter(r=>(r as any).kind==='intake'&&(r as any).id===child.id) as any[];
  assert.ok(regs.length>=1,'intake route registered');
  assert.equal(regs.at(-1).bound_intake_id,parent.id,'parent pointer stored for continuation lookup');
 }finally{Math.random=random;}
});

test('continuation worker bound to parent resolves child intake routes via fast path and live fallback (t4013u)',async()=>{
 const database=new DatabaseSync(':memory:');
 const state:any={storage:{async setAlarm(){},async deleteAlarm(){},sql:{exec(q:string,...a:any[]){const s=database.prepare(q);const rows=s.columns().length?s.all(...a):(s.run(...a),[]);return{toArray:()=>rows};}},transactionSync(fn:()=>unknown){database.exec('BEGIN');try{const v=fn();database.exec('COMMIT');return v;}catch(e){database.exec('ROLLBACK');throw e;}}},blockConcurrencyWhile:(fn:()=>unknown)=>Promise.resolve(fn())};
 const parentId='11111111-1111-4111-8111-111111111111';
 const childFast='22222222-2222-4222-8222-222222222222';
 const childFallback='33333333-3333-4333-8333-333333333333';
 const childOwner='org/b';
 const liveParents=new Map<string,string>([[childFallback,parentId]]);
 const projectFetch=async(request:Request)=>{
  const path=new URL(request.url).pathname;
  const m=path.match(/^\/_internal\/model-constraint-ancestor\/([^/]+)$/);
  if(m){
   const id=decodeURIComponent(m[1]);
   const live=liveParents.get(id);
   if(id===childFast)return Response.json({id,parent_intake_id:parentId,source_json:'{}'});
   if(live!==undefined)return Response.json({id,parent_intake_id:live,source_json:'{}'});
   return Response.json({error:'intake_not_found'},{status:404});
  }
  return Response.json({ok:true});
 };
 let control:ControlDO;
 const stub={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({ok:true})})};
 const env:any={CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:(i:string|Request,init?:RequestInit)=>control.fetch(i instanceof Request?i:new Request(i,init))})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:projectFetch})},MACHINES:stub,ACCOUNTS:stub,MAILBOXES:stub};
 control=new ControlDO(state,env);
 const call=(p:string,m='GET',b?:unknown,a:unknown=admin)=>control.fetch(new Request('https://control.test'+p,{method:m,headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(a)},...(b===undefined?{}:{body:JSON.stringify(b)})}));
 const continuation={id:'session:99999999-9999-4999-8999-999999999999',kind:'agent',resource_id:parentId,scopes:['intake:read']};
 const stranger={id:'session:88888888-8888-4888-8888-888888888888',kind:'agent',resource_id:'00000000-0000-4000-8000-000000000000',scopes:['intake:read']};
 assert.equal((await call('/_routes/register','POST',{kind:'intake',id:childFast,owner:childOwner,resource_id:childOwner,participants:[],bound_intake_id:parentId})).status,200);
 assert.equal((await call('/_routes/register','POST',{kind:'intake',id:childFallback,owner:childOwner,resource_id:childOwner,participants:[]})).status,200);
 const fast=await call('/api/routes/intake/'+childFast,'GET',undefined,continuation);
 assert.equal(fast.status,200,'fast path via stored parent pointer');
 assert.equal(((await fast.json()) as any).route.id,childFast);
 const fallback=await call('/api/routes/intake/'+childFallback,'GET',undefined,continuation);
 assert.equal(fallback.status,200,'live fallback when the stored pointer is absent');
 assert.equal(((await fallback.json()) as any).route.id,childFallback);
 assert.equal((await call('/api/routes/intake/'+childFast,'GET',undefined,stranger)).status,403);
 assert.equal((await call('/api/routes/intake/'+childFallback,'GET',undefined,stranger)).status,403);
 database.close();
});

test('only operators may change constraints; start bodies and worker metadata cannot override ancestry',async()=>{
 const f=fixture({modelCandidates:scopedModels}),own=await intake(f,'constraint-authority');
 const writer={id:'human:writer',kind:'operator',scopes:['intake:read','intake:write','session:start','project:org/a']};
 assert.equal((await f.call('/api/intakes?project=org/a','POST',{
  key:'writer-create-plain',title:'Writer',text:'Ordinary project write authority',acceptance_criteria:['Result']},writer)).status,201);
 for(const actor of [writer,{id:'session:worker',kind:'agent',resource_id:own.id,scopes:['intake:append']}]){
  assert.equal((await f.call('/api/intakes/'+own.id,'PATCH',{key:'deny-'+actor.id,model_constraints:null},actor)).status,403);
 }
 assert.equal((await f.call('/api/intakes?project=org/a','POST',{
  key:'writer-create',title:'Writer',text:'No authority',acceptance_criteria:['Result'],model_constraints:sonnetConstraint},writer)).status,403);
 const forged=await f.call('/api/intakes/'+own.id+'/start','POST',{
  key:'forged-start',workspace:'/owned/scope',model_constraints:[]});
 assert.equal(forged.status,403);assert.equal((await body(forged)).error,'model_constraints_start_forbidden');
 for(const [index,rule] of [{},{efforts:[]},{models_by_engine:{claude:[]}}].entries()){
  const result=await f.call('/api/intakes/'+own.id,'PATCH',{key:'invalid-'+index,model_constraints:rule});
  assert.equal(result.status,400);assert.equal((await body(result)).error,'invalid_model_constraints');
 }
});

test('auth fallback reloads inherited restrictions and never restores a forbidden high-weight model',async()=>{
 const sol={id:'sol-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[sol,...scopedModels]}),random=Math.random;Math.random=()=>0;
 try{
  const parent=await intake(f,'fallback-parent');
  const created=await f.call('/api/intakes?project=org/a','POST',{key:'fallback-child',title:'Child',text:'Do work',acceptance_criteria:['Result'],parent_intake_id:parent.id});
  const child=(await body(created)).intake;
  assert.equal((await f.call('/api/intakes/'+child.id+'/start','POST',{key:'scoped-fallback',workspace:'/owned/scope'})).status,201);
  const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any;
  assert.equal(JSON.parse(first.launch_spec_json).model,'gpt-6.1-sol');
  assert.equal((await f.call('/api/intakes/'+parent.id,'PATCH',{key:'parent-policy-during-offer',model_constraints:sonnetConstraint})).status,200);
  const fallback=await f.call('/_internal/auth-fallback','POST',{operation_id:first.operation_id,
   attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,
   epoch:first.epoch,reason:'provider_auth_failed'});
  assert.equal(fallback.status,200,JSON.stringify(await fallback.clone().json()));
  const next=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id) as any;
  assert.equal(JSON.parse(next.launch_spec_json).model,'sonnet');
  assert.deepEqual(JSON.parse(next.routing_json).model_constraint_sources,[{intake_id:parent.id,constraint:sonnetConstraint}]);
 }finally{Math.random=random;}
});

test('concurrent parent restriction edit fences a prepared draw before a saga can be persisted',async()=>{
 let f:ReturnType<typeof fixture>,parentId='',changed=false;
 f=fixture({modelCandidates:scopedModels,machineFetch:async request=>{
  if(new URL(request.url).pathname==='/_internal/workspace-preflight'&&!changed){
   changed=true;
   assert.equal((await f.call('/api/intakes/'+parentId,'PATCH',{key:'racing-parent',model_constraints:sonnetConstraint})).status,200);
   return Response.json({checked:true,ok:true});
  }
  return Response.json({state:'offered'});
 }});
 const parent=await intake(f,'racing-parent');parentId=parent.id;
 const response=await f.call('/api/intakes?project=org/a','POST',{key:'racing-child',title:'Child',text:'Work',acceptance_criteria:['Result'],parent_intake_id:parent.id});
 const child=(await body(response)).intake;
 const result=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'racing-start',workspace:'/owned/scope'});
 assert.equal(result.status,409);assert.equal((await body(result)).error,'intake_model_constraints_changed');
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any).n,0);
 assert.equal(f.capReleases.length,1,'capacity reservation released without a launch');
});

test('normal verifier, pinned continuation and unpinned second retry all enforce current ancestor constraints',async()=>{
 const sol={id:'sol-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true};
 const random=Math.random;Math.random=()=>0;
 try{
  for(const mode of ['verifier','continuation','second-retry']){
   const f=fixture({modelCandidates:[...scopedModels,sol]}),parent=await intake(f,'auto-parent-'+mode);
   const created=await f.call('/api/intakes?project=org/a','POST',{
    key:'auto-child-'+mode,title:'Read-only audit',text:'Read-only source review; no code changes',
    acceptance_criteria:['Record source findings'],code_task:false,parent_intake_id:parent.id});
   const child=(await body(created)).intake;
   if(mode!=='continuation')assert.equal((await f.call('/api/intakes/'+parent.id,'PATCH',{
    key:'auto-parent-rule-'+mode,model_constraints:sonnetConstraint})).status,200);
   const model=mode==='verifier'?'gpt-6.1-sol':mode==='continuation'?'opus':'sonnet';
   const started=await f.call('/api/intakes/'+child.id+'/start','POST',{
    key:'auto-start-'+mode,workspace:'/owned/scope',model,effort:'medium'});
   assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
   const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(child.id) as any;
   if(mode==='second-retry'){
    // A retained legacy attempt has no completion contract. Exercise the real
    // second-retry builder; an explicit pin must survive it.
    const route=JSON.parse(first.routing_json);delete route.completion_contract;
    f.sql.prepare("UPDATE dispatch_sagas SET state='complete',routing_json=? WHERE operation_id=?").run(JSON.stringify(route),first.operation_id);
    f.sql.prepare("UPDATE intakes SET status='failed',final_evidence_json='{}' WHERE id=?").run(child.id);
    const row=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(child.id) as any;
    await (f.project as any).startFailedIntakeRetry({...row,saga_operation_id:first.operation_id,
     saga_machine_id:first.machine_id,launch_spec_json:first.launch_spec_json,routing_json:JSON.stringify(route)},1,'launch_failed',Date.now());
   }else{
    f.sql.prepare("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?").run(first.operation_id);
    const binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,
     session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,native_id:crypto.randomUUID()};
    assert.equal((await f.call('/_internal/started','POST',binding)).status,201);
    if(mode==='verifier')assert.equal((await f.call('/api/intakes/'+child.id+'/events','POST',{
     key:'auto-complete',event:{kind:'task_complete',session_id:first.session_id,
      acceptance:[{status:'met',proof:'Read-only findings recorded in owned audit output'}]}})).status,201);
    assert.equal((await f.call('/_internal/finish','POST',{...binding,exit_code:0,native_exit_confirmed:true,
     evidence:{result:'exit',native_deadline:{exceeded:false}}})).status,200);
    if(mode==='continuation')assert.equal((await f.call('/api/intakes/'+parent.id,'PATCH',{
     key:'auto-parent-rule-'+mode,model_constraints:sonnetConstraint})).status,200);
    await f.project.alarm();
   }
   const sagas=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').all(child.id) as any[];
   if(mode==='continuation'){
    assert.equal(sagas.length,1,'a now-forbidden pinned continuation must never launch Opus');
    const final=JSON.parse((f.sql.prepare('SELECT final_evidence_json FROM intakes WHERE id=?').get(child.id) as any).final_evidence_json);
    assert.equal(final.completion.continuation.last_reason,'model_policy_unavailable');
   }else{
    assert.equal(sagas.length,2,mode);
    const next=sagas.find(row=>row.session_id!==first.session_id)!;
    assert.equal(JSON.parse(next.launch_spec_json).model,mode==='verifier'?'sonnet':mode==='second-retry'?'sonnet':'gpt-6.1-sol',mode);
    if(mode==='second-retry')assert.ok(JSON.parse(next.routing_json).model_pin,'explicit pin preserved across legacy retry');
    assert.deepEqual(JSON.parse(next.routing_json).model_constraint_sources,[{intake_id:parent.id,constraint:sonnetConstraint}]);
   }
  }
 }finally{Math.random=random;}
});

test('real Machine pins the offered timeout and uses it for admission across a daemon upgrade', async () => {
  for (const [advertised, requested, effective] of [[undefined, undefined, 7200], [10800, undefined, 10800], [undefined, 3600, 3600]]) {
    const database = new DatabaseSync(':memory:');
    const frames: any[] = [];
    let advertisedLimit = advertised;
    const socket = {
      readyState: 1,
      deserializeAttachment: () => ({ machine_id: 'h1', actor_id: 'machine:h1', generation: '1',
        max_task_timeout_seconds: advertisedLimit }),
      send: (frame: string) => frames.push(JSON.parse(frame)),
    };
    const context: any = {
      getWebSockets: () => [socket],
      blockConcurrencyWhile: (callback: () => unknown) => Promise.resolve(callback()),
      storage: {
        sql: { exec(query: string, ...args: any[]) {
          const statement = database.prepare(query);
          return { toArray: () => statement.columns().length ? statement.all(...args) : (statement.run(...args), []) };
        } },
        transactionSync(callback: () => unknown) {
          database.exec('BEGIN');
          try { const result = callback(); database.exec('COMMIT'); return result; }
          catch (error) { database.exec('ROLLBACK'); throw error; }
        },
        async getAlarm() { return null; },
        async setAlarm() {},
      },
    };
    const f = fixture({ machineFetch: request => machine.fetch(request), modelCandidates: scopedModels });
    const machine = new MachineDO(context, {
      CONTROL: { idFromName: (id: string) => id, get: () => ({ fetch: async () => Response.json({ authorized: true }) }) },
      PROJECTS: { idFromName: (id: string) => id, get: () => ({ fetch: (request: Request) => f.project.fetch(request) }) },
    } as any);
    const own = await intake(f);
    const start = await f.call('/api/intakes/' + own.id + '/start', 'POST', {
      key: 'timeout-start', purpose: 'fix', workspace: '/owned/timeout', timeout_seconds: requested,
    });
    assert.equal(start.status, 201, await start.clone().text());
    const first = frames.find(frame => frame.type === 'session.offer').offer;
    assert.equal(first.launch.timeout_seconds, effective);
    assert.match(first.launch.prompt, new RegExp(`Session deadline: ${effective}s`));
    assert.equal(Object.hasOwn(first.launch, '_hub_timeout_negotiated'), false);

    advertisedLimit = 10800;
    await machine.webSocketMessage(socket as any, JSON.stringify({ type: 'resync' }));
    assert.deepEqual(frames.filter(frame => frame.type === 'session.offer').at(-1).offer, first);
    await machine.webSocketMessage(socket as any, JSON.stringify({
      type: 'offer_ack', session_id: first.session_id, epoch: first.epoch,
    }));
    assert.equal(frames.at(-1).type, 'ack');
    const admission = await machine.fetch(new Request(`https://machine.test/api/sessions/${first.session_id}/admission`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify({
        id: 'machine:h1', kind: 'machine', resource_id: 'h1', scopes: ['session:admit'],
      }) },
      body: JSON.stringify({ operation_id: first.operation_id, epoch: first.epoch }),
    }));
    assert.equal(admission.status, 200, await admission.clone().text());
    const admitted = database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get(first.operation_id) as any;
    assert.equal((await body(admission)).runtime_deadline, admitted.observed_at + effective * 1000);
    database.close();
  }
});

test('real Machine claim carries repo label binding through normal, aborted and legacy terminal paths',async()=>{
 for(const outcome of ['normal','aborted','legacy']){
  const database=new DatabaseSync(':memory:'),sockets:any[]=[];
  const context:any={storage:{sql:{exec(query:string,...args:any[]){const statement=database.prepare(query);return{toArray:()=>statement.columns().length?statement.all(...args):(statement.run(...args),[])};}},
   transactionSync(callback:()=>unknown){database.exec('BEGIN');try{const value=callback();database.exec('COMMIT');return value;}catch(error){database.exec('ROLLBACK');throw error;}},
   async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){}},blockConcurrencyWhile:(callback:()=>unknown)=>Promise.resolve(callback()),getWebSockets:()=>sockets};
  let machine:MachineDO;
  const f=fixture({machineFetch:request=>machine.fetch(request)});
  let delayClaim=true;
  machine=new MachineDO(context,{
   CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,revoked:true})})},
   PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:async(request:Request)=>{
    // A claim may reach Project without metadata before a new host reconnects.
    if(new URL(request.url).pathname==='/_internal/claim'&&delayClaim){
     const value=await request.json() as any;delete value.workspace_binding;delayClaim=false;
     return f.call('/_internal/claim','POST',value);
    }
    return f.project.fetch(request);
   }})},
  } as any);
  const own=await intake(f,'label-'+outcome),start={key:'label-start-'+outcome,workspace:'relay',engine:'shell',machine_id:'h1'};
  assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
  const binding={version:1,requested_workspace:'relay',resolved_workspace:'/'+'\u754c'.repeat(1023)};
  const frames:any[]=[];
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'label'}),send:(value:string)=>frames.push(JSON.parse(value))};
  sockets.push(socket);
  await machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:saga.session_id,epoch:saga.epoch,workspace_binding:binding}));
  assert.equal(frames.at(-1).type,'ack');
  const call=(suffix:string,receipt:unknown)=>machine.fetch(new Request('https://machine.test/api/sessions/'+saga.session_id+suffix,{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report']})},body:JSON.stringify(receipt)}));
  const native='11111111-2222-4333-8444-555555555555',now=Date.now();
  if(outcome==='normal')assert.equal((await call('/started',{operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:native})).status,201);
  const admitted=database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get(saga.attempt_operation_id) as any;
  const launch=JSON.parse(saga.launch_spec_json);
  const receipt=outcome==='legacy'?{
   operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:null,launch_failed:true,failure_kind:'legacy_census_absent',native_outcome:'unconfirmed',
   evidence:{source:'aplexer_all_registry_census',started_at_ms:now-10,observed_at_ms:now,row_count:2,sha256:'a'.repeat(64),complete:true,match_count:0,
    workspace:binding.resolved_workspace,tag:'task-hub2-'+saga.session_id,dispatch_provenance:'legacy_unknown'},
  }:{operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:native,exit_code:0,native_exit_confirmed:true,
   ...(outcome==='aborted'?{launch_failed:true}:{}),evidence:{source:'aplexer_status',containment_empty:true,
    native_identity:{id:native,tag:'task-hub2-'+saga.session_id,workspace:binding.resolved_workspace},native_exit:{code:0,exited_at_ms:Date.now()},
    native_deadline:{deadline_ms:admitted.observed_at+launch.timeout_seconds*1000,exceeded:false}}};
  if(outcome!=='legacy'){
   const evidence=receipt.evidence as any;
   evidence.padding='';
   evidence.padding='x'.repeat(8192-new TextEncoder().encode(JSON.stringify(evidence)).byteLength);
   assert.equal(new TextEncoder().encode(JSON.stringify(evidence)).byteLength,8192);
   assert.equal((await call('/finish',{...receipt,evidence:{...evidence,padding:evidence.padding+'x'}})).status,413);
  }
  const finished=await call('/finish',receipt);
  assert(finished.status<300,JSON.stringify(await finished.json()));
  assert.equal((await call('/finish',receipt)).status,200);
  for(const row of database.prepare('SELECT kind,payload_json FROM machine_outbox').all() as any[]){
   const cap=({claim:8192,started:8192,finish:16384,'legacy-launch-failure':12288} as Record<string,number>)[row.kind];
   if(cap){
    const size=Buffer.byteLength(row.payload_json,'utf8');assert(size<=cap,`${row.kind}: ${size} > ${cap}`);
    if(row.kind==='finish')assert(size>8192,'fixture must include full evidence plus binding');
    if(row.kind==='legacy-launch-failure')assert(size>4096,'fixture must exercise expanded internal Unicode envelope');
   }
  }
  const saved=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any;
  assert.equal(saved.request_digest,saga.request_digest);assert.equal(saved.launch_spec_json,saga.launch_spec_json);
  assert.deepEqual(JSON.parse(saved.routing_json).workspace_binding,binding);
  assert.equal(saved.state,'complete');
  const task=(await body(await f.call('/api/intakes/'+own.id))).intake;
  assert.equal(task.status,outcome==='normal'?'completed-awaiting-review':'failed');
  assert.equal(task.dispatch.workspace,binding.resolved_workspace);assert.equal(task.dispatch.requested_workspace,'relay');
  assert.equal((f.sql.prepare("SELECT COUNT(*) AS n FROM intake_events WHERE task_id=? AND kind='native_session_started'").get(own.id) as any).n,outcome==='normal'?1:0);
  f.restart();
  assert.equal((await body(await f.call('/api/intakes/'+own.id))).intake.dispatch.workspace,binding.resolved_workspace);
 }
});

test('Project binding replay cannot rebind absolute intent or clear a pinned label',async()=>{
 for(const [index,workspace] of ['relay','/owned/original','C:\\Work\\original'].entries()){
  const f=fixture({hostOs:workspace.startsWith('C:')?'windows':'linux'}),own=await intake(f,'project-binding-'+index);
  await f.call('/api/intakes/'+own.id+'/start','POST',{key:'binding-start',workspace,engine:'shell',machine_id:'h1'});
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
  const receipt={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch};
  const binding={version:1,requested_workspace:workspace,resolved_workspace:'/owned/relay'};
  if(workspace!=='relay'){
   assert.equal((await f.call('/_internal/claim','POST',{...receipt,workspace_binding:binding})).status,409);
   assert.equal((f.sql.prepare('SELECT state FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).state,'offered');
   continue;
  }
  assert.equal((await f.call('/_internal/claim','POST',{...receipt,workspace_binding:binding})).status,200);
  assert.equal((await f.call('/_internal/claim','POST',receipt)).status,200);
  assert.equal((await f.call('/_internal/claim','POST',{...receipt,epoch:saga.epoch+1,workspace_binding:binding})).status,409);
  assert.equal((await f.call('/_internal/claim','POST',{...receipt,workspace_binding:{...binding,resolved_workspace:'/foreign'}})).status,409);
  assert.deepEqual(JSON.parse((f.sql.prepare('SELECT routing_json FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).routing_json).workspace_binding,binding);
 }
});

test('internal workspace metadata envelopes remain byte bounded and malformed JSON fails closed',async()=>{
 const f=fixture();
 for(const [path,limit] of [['/_internal/claim',8192],['/_internal/started',8192],
                           ['/_internal/reaped',12288],['/_internal/finish',16384]] as const){
  const response=await f.call(path,'POST',{padding:'x'.repeat(limit)});
  assert.equal(response.status,413,path);
  assert.equal((await body(response)).error,'body_too_large');
  const malformed=await f.project.fetch(new Request('https://p.test'+path,{method:'POST',body:'{invalid'}));
  assert.equal(malformed.status,400,path);
 }
});
test('Codex reserve: a real Project start needs fresh known quota above 15 and never falls back to an unknown or low Codex',async()=>{
 const codex={id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true};
 const claude={id:'claude-sonnet',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const originalRandom=Math.random;Math.random=()=>0;
 try{
  for(const quota of [6,15,null]){
   const only=fixture({modelCandidates:[codex],codexQuota:quota}),own=await intake(only,'reserve-only');
   const refused=await only.call('/api/intakes/'+own.id+'/start','POST',{key:'reserve-only',workspace:'/tmp/synthetic-reserve',purpose:'think'});
   assert.equal(refused.status,503,String(quota));assert.equal((await body(refused)).error,'model_policy_unavailable');
   assert.equal((only.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,0,'no launch is created for '+quota);
   const mixed=fixture({modelCandidates:[codex,claude],codexQuota:quota,accountHosts:{codex:['h1'],claude:['h1']}}),other=await intake(mixed,'reserve-mixed');
   assert.equal((await mixed.call('/api/intakes/'+other.id+'/start','POST',{key:'reserve-mixed',workspace:'/tmp/synthetic-reserve',purpose:'think'})).status,201);
   assert.equal(JSON.parse((mixed.sql.prepare('SELECT launch_spec_json FROM dispatch_sagas WHERE intake_id=?').get(other.id) as any).launch_spec_json).engine,'claude',String(quota));
  }
  const healthy=fixture({modelCandidates:[codex],codexQuota:16}),own=await intake(healthy,'reserve-ok');
  assert.equal((await healthy.call('/api/intakes/'+own.id+'/start','POST',{key:'reserve-ok',workspace:'/tmp/synthetic-reserve',purpose:'think'})).status,201);
  assert.equal(JSON.parse((healthy.sql.prepare('SELECT launch_spec_json FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).launch_spec_json).engine,'codex');
 }finally{Math.random=originalRandom;}
});
test('model-less start falls back to another allowed model after an auth failure',async()=>{
 const candidates=[
  {id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
  {id:'claude-sonnet',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
 ];
 const f=fixture({modelCandidates:candidates,accountHosts:{codex:['h1'],claude:['h2']}}),originalRandom=Math.random;Math.random=()=>0;
 try{
  const own=await intake(f,'auth-fallback'),start={key:'auth-fallback',workspace:'/tmp/synthetic-auth-fallback',purpose:'think'};
  const accepted=await f.call('/api/intakes/'+own.id+'/start','POST',start);assert.equal(accepted.status,201);
  const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
  assert.equal(JSON.parse(first.launch_spec_json).engine,'codex');
  assert.equal(JSON.parse(first.launch_spec_json).purpose,'think');
  assert.equal(first.state,'offered');
  const fallback=await f.call('/_internal/auth-fallback','POST',{operation_id:first.operation_id,
   attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,
   epoch:first.epoch,reason:'provider_auth_failed'});
  const fallbackBody=await body(fallback);assert.equal(fallback.status,200,JSON.stringify(fallbackBody));assert.equal(fallbackBody.fallback,true);
  const next=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id) as any;
  assert.equal(next.attempt,1);assert.equal(next.state,'offered');
  assert.equal(next.machine_id,'h2');
  assert.equal((f.sql.prepare('SELECT assigned_machine_id FROM intakes WHERE id=?').get(own.id) as any).assigned_machine_id,'h2');
  assert.equal(JSON.parse(next.launch_spec_json).purpose,'think');
  assert.equal(JSON.parse(next.launch_spec_json).engine,'claude');assert.equal(JSON.parse(next.launch_spec_json).model,'sonnet');
 }finally{Math.random=originalRandom;}
});
test('intake edits preserve original ask and notes/history; archive search paginates retained data',async()=>{
 const f=fixture(),initial=await intake(f);
 const edited=await f.call('/api/intakes/'+initial.id,'PATCH',{key:'edit',expected_updated_at:initial.updated_at,title:'Revised title',text:'Revised behavior',priority:0,note:'Operator clarification',status:'archived'});assert.equal(edited.status,200);
 const current=(await body(await f.call('/api/intakes/'+initial.id))).intake;assert.equal(current.original_ask.text,'Original requested behavior');assert.equal(current.title,'Revised title');assert.equal(current.priority,0);assert.equal(current.status,'archived');
 const history=await body(await f.call('/api/intakes/'+initial.id+'/history'));assert(history.events.some((e:any)=>e.body.note==='Operator clarification'));
 const search=await body(await f.call('/api/intakes?project=org/a&q=Original'));assert.equal(search.items[0].id,initial.id);assert.equal(search.filtered_page,true);
 assert.equal((await f.call('/api/intakes/'+initial.id,'PATCH',{key:'foreign',note:'bad'},{id:'agent:x',kind:'agent',resource_id:'other',scopes:['intake:write']})).status,403);
 assert.equal((await f.call('/api/intakes/'+initial.id,'PATCH',{key:'stale',expected_updated_at:-1,priority:1})).status,409);
});
test('long verbatim acceptance criteria are accepted and criteria failures name the exact check',async()=>{
 const f=fixture(),verbatim='AC1 verbatim: '+'Alexey words '.repeat(170);assert(verbatim.length>2100);
 const created=await f.call('/api/intakes?project=org/a','POST',{key:'long-ac',title:'Long AC',text:'Long verbatim criterion',acceptance_criteria:[verbatim,'AC2 short t12a']});
 assert.equal(created.status,201);const stored=(await body(created)).intake;assert.equal(stored.acceptance_criteria[0],verbatim.trim());
 const reject=async(criteria:unknown,code:string,detail:RegExp)=>{const result=await f.call('/api/intakes?project=org/a','POST',{key:'bad-'+code,title:'Bad',text:'Bad criteria',acceptance_criteria:criteria});assert.equal(result.status,400);const value=await body(result);assert.equal(value.error,code);assert.match(value.detail,detail);};
 await reject(['ok','x'.repeat(6001)],'acceptance_criterion_too_long',/criterion 2 is 6001 characters; max 6000/);
 await reject([],'acceptance_criteria_required',/at least one/);
 await reject(['ok','  '],'acceptance_criterion_empty',/criterion 2/);
 await reject(['AC1 free text','invented line without citation'],'acceptance_criterion_missing_t_id',/criterion 2 \(AC2\).*invented line without citation/);
 await reject(['AC1 free text','ok t5','longer words like t5xy or at5 do not count'],'acceptance_criterion_missing_t_id',/criterion 3/);
 const lintEdit=await f.call('/api/intakes/'+stored.id,'PATCH',{key:'edit-no-tid',acceptance_criteria:['first','second without id']});assert.equal(lintEdit.status,400);assert.equal((await body(lintEdit)).error,'acceptance_criterion_missing_t_id');
 assert.equal((await f.call('/api/intakes/'+stored.id,'PATCH',{key:'edit-tid',acceptance_criteria:['first','second cites t3416u']})).status,200);
 await reject(Array.from({length:33},(_,i)=>'AC'+i),'acceptance_criteria_too_many',/33 criteria; max 32/);
 const edit=await f.call('/api/intakes/'+stored.id,'PATCH',{key:'edit-long',acceptance_criteria:['y'.repeat(6001)]});assert.equal(edit.status,400);assert.equal((await body(edit)).error,'acceptance_criterion_too_long');
 assert.equal((await f.call('/api/intakes/'+stored.id,'PATCH',{key:'edit-ok',acceptance_criteria:[verbatim]})).status,200);
});

test('schedule adapter creates distinct child provenance and actual launch saga, replay creates no duplicate',async()=>{
 const f=fixture(),parent=await intake(f);
 const created=await body(await f.call('/api/schedules','POST',{key:'writer',intake_id:parent.id,kind:'writer',interval_ms:60000,overlap:'allow',payload:{start:{workspace:'/tmp/synthetic-workspace',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test only'}}}));
 (f.project as any).db.run('UPDATE work_schedules SET next_due=? WHERE id=?',Date.now()-1,created.schedule.id);
 await f.project.alarm();
 const rows=f.sql.prepare('SELECT * FROM intakes WHERE schedule_id=?').all(created.schedule.id) as any[];assert.equal(rows.length,1);assert.equal(rows[0].parent_intake_id,parent.id);assert.equal(rows[0].status,'queued');assert.equal(JSON.parse(rows[0].source_json).type,'schedule');assert(rows[0].session_id);
 assert(f.routes.some(r=>r.kind==='session'&&r.owner==='h1'&&r.resource_id==='org/a'&&r.bound_intake_id===rows[0].id));
 const before=f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any;
 (f.project as any).db.run("UPDATE schedule_occurrences SET state='pending',next_attempt=?,result_json=NULL",Date.now()-1);await f.project.alarm();assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,before.n);assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM intakes WHERE schedule_id=?').get(created.schedule.id) as any).n,1);
 assert.equal((await f.call('/api/schedules','POST',{key:'bad-shell',intake_id:parent.id,kind:'root',interval_ms:60000,payload:{engine:'shell'}},{id:'agent:writer',kind:'agent',resource_id:'org/a',scopes:['schedule:write','intake:read','session:start']})).status,403);
});


test('worker append is exact-intake scoped, immutable key fenced and cannot alter acceptance or task state',async()=>{
 const f=fixture(),own=await intake(f,'own'),foreign=await intake(f,'foreign'),worker={id:'session:worker',kind:'agent',resource_id:own.id,scopes:['intake:read','intake:append','claim:write','claim:read']},append={key:'worker-note',note:'Bound progress',evidence:{result:'synthetic semantic proof'}};
 assert.equal((await f.call('/api/intakes/'+own.id+'/append','POST',append,worker)).status,201);
 assert.equal((await f.call('/api/intakes/'+own.id+'/append','POST',append,worker)).status,200);
 assert.equal((await f.call('/api/intakes/'+own.id+'/append','POST',{...append,note:'changed'},worker)).status,409);
 assert.equal((await f.call('/api/intakes/'+foreign.id+'/append','POST',append,worker)).status,403);
 assert.equal((await f.call('/api/intakes/'+own.id+'/append','POST',{...append,acceptance_criteria:['injected']},worker)).status,400);
 assert.equal((await f.call('/api/intakes/'+own.id,'PATCH',{key:'change-ac',acceptance_criteria:['injected']},worker)).status,403);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'privilege-escalation'},worker)).status,403);
 const after=(await body(await f.call('/api/intakes/'+own.id))).intake;assert.deepEqual(after.acceptance_criteria,['Actual result']);assert.equal(after.status,'open');
 const history=await body(await f.call('/api/intakes/'+own.id+'/history'));assert.equal(history.events.filter((e:any)=>e.kind==='worker_append').length,1);
});
test('event sequence cache publishes only committed state and reloads correctly after same-version restart',async()=>{
 const f=fixture(),own=await intake(f),project=f.project as any;
 assert.throws(()=>project.transaction(()=>{project.appendEvent(own.id,'rolled-back','human:admin','note',{note:'must disappear'},Date.now());throw Error('abort');}));
 await f.call('/api/intakes/'+own.id,'PATCH',{key:'after-rollback',note:'committed'});
 const history=await body(await f.call('/api/intakes/'+own.id+'/history'));assert.deepEqual(history.events.map((e:any)=>e.seq),[1,2]);assert.equal(history.events.some((e:any)=>e.body.note==='must disappear'),false);
 f.restart();await f.call('/api/intakes/'+own.id,'PATCH',{key:'after-restart',note:'persisted restart'});const resumed=await body(await f.call('/api/intakes/'+own.id+'/history'));assert.deepEqual(resumed.events.map((e:any)=>e.seq),[1,2,3]);
});
test('failed task retry requires native exit and release evidence, preserves old key and creates a new immutable session',async()=>{
 const f=fixture(),own=await intake(f,'retry'),start={key:'first',workspace:'/tmp/synthetic-retry',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status<300,true);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any,db=(f.project as any).db,native='11111111-1111-4111-8111-111111111111';
 // Machine admission is synthetic in this unit fixture; actual public native gates cover the host seam.
 db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",first.operation_id);
 const binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,native_id:native};
 assert.equal((await f.call('/_internal/started','POST',binding)).status,201);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,exit_code:1,native_exit_confirmed:false,evidence:{result:'failed'}})).status,400);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'premature'})).status,409);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,exit_code:1,native_exit_confirmed:true,evidence:{result:'failed'}})).status,200);
 const replay=await f.call('/api/intakes/'+own.id+'/start','POST',start);assert.equal(replay.status<300,true);assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,1);
 const retried=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'second'});assert.equal(retried.status<300,true);
 const current=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;assert.notEqual(current.session_id,first.session_id);assert.equal(current.status,'queued');assert.equal(current.final_evidence_json,null);
 assert.equal((f.sql.prepare('SELECT state FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id) as any).state,'complete');
 assert.equal((await f.call('/_internal/finish','POST',{...binding,exit_code:1,native_exit_confirmed:true,evidence:{result:'failed'}})).status,200);
 assert.equal((f.sql.prepare('SELECT session_id FROM intakes WHERE id=?').get(own.id) as any).session_id,current.session_id);
});
test('an exact lost receipt closes capacity and records loss without claiming stop',async()=>{
 const f=fixture({lostReleaseFailures:1}),task=await intake(f,'host-inventory-loss');
 const start={key:'start-before-loss',workspace:'/tmp/synthetic-loss',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+task.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(task.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?").run(saga.operation_id);
 const nativeId='native-historical-id';
 const receipt={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:nativeId,
  reason:'host_inventory_stale',lost:true,observed_at:Date.now(),inventory_observed_at:Date.now()-301_000};
 assert.equal((await f.call('/_internal/reaped','POST',{...receipt,epoch:receipt.epoch+1})).status,409);
 assert.equal((await f.call('/_internal/reaped','POST',{...receipt,inventory_observed_at:Date.now()})).status,400);
 const result=await f.call('/_internal/reaped','POST',receipt);
 assert.equal(result.status,503);
 assert.equal((await body(result)).error,'session_cap_release_pending');
 f.restart();
 const duplicate=await f.call('/_internal/reaped','POST',receipt);
 assert.equal(duplicate.status,200);
 assert.deepEqual(await body(duplicate),{lost:true,duplicate:true,session_id:saga.session_id});
 const delayedStart=await f.call('/_internal/started','POST',receipt);
 assert.deepEqual(await body(delayedStart),{started:false,lost:true,duplicate:true});
 const delayedClaim=await f.call('/_internal/claim','POST',receipt);
 assert.deepEqual(await body(delayedClaim),{claimed:false,lost:true,duplicate:true});
 const finished=f.sql.prepare('SELECT status,final_evidence_json FROM intakes WHERE id=?').get(task.id) as any;
 assert.equal(finished.status,'failed');
 assert.equal(JSON.parse(finished.final_evidence_json).lost,true);
 assert.equal(JSON.parse(finished.final_evidence_json).stopped,undefined);
 const history=await body(await f.call('/api/intakes/'+task.id+'/history'));
 assert.equal(history.events.filter((event:any)=>event.kind==='session_lost').length,1);
 assert.deepEqual(f.capReleases,Array.from({length:2},()=>({operation_id:saga.operation_id,session_id:saga.session_id})));
});

test('terminal stop releases an intake for retry and no-native launch timeout is a visible failure',async()=>{
 const f=fixture(),stoppedIntake=await intake(f,'stop-retry'),start={key:'stop-first',workspace:'/tmp/synthetic-stop-retry',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+stoppedIntake.id+'/start','POST',start)).status,201);
 let saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(stoppedIntake.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='claimed' WHERE operation_id=?").run(saga.operation_id);
 let result=await f.call('/_internal/stopped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,reason:'stop_confirmed',observed_at:Date.now()});
 assert.equal(result.status,200);assert.equal((await body(result)).stopped,true);
 let intakeRow=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(stoppedIntake.id) as any;
 assert.equal(intakeRow.status,'failed');assert.equal(JSON.parse(intakeRow.final_evidence_json).stopped,true);
 assert.equal((await f.call('/api/intakes/'+stoppedIntake.id+'/start','POST',{...start,key:'stop-retry-again'})).status,201);
 const timeoutIntake=await intake(f,'launch-timeout'),timeoutStart={key:'timeout-first',workspace:'/tmp/synthetic-launch-timeout',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+timeoutIntake.id+'/start','POST',timeoutStart)).status,201);
 saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(timeoutIntake.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='claimed' WHERE operation_id=?").run(saga.operation_id);
 result=await f.call('/_internal/reaped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:null,reason:'launch_timeout_no_native',launch_failed:true,observed_at:Date.now()});
 assert.equal(result.status,200);assert.equal((await body(result)).failed,true);
 intakeRow=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(timeoutIntake.id) as any;
 const proof=JSON.parse(intakeRow.final_evidence_json);
 assert.equal(intakeRow.status,'failed');assert.equal(proof.launch_failed,true);assert.equal(proof.native_id_absent,true);
 assert.equal(proof.reaped,true);assert.equal(proof.session_id,saga.session_id);assert.equal(proof.reason,'launch_timeout_no_native');
 assert.equal(proof.native_id,null);assert.equal(Number.isSafeInteger(proof.observed_at),true);assert.equal(proof.stopped,undefined);
 const history=await body(await f.call('/api/intakes/'+timeoutIntake.id+'/history'));
 assert(history.events.some((event:any)=>event.kind==='session_launch_failed'&&event.body.reason==='launch_timeout_no_native'));
});
test('a queued scratch intake can be archived after its dispatch fence is recorded',async()=>{
 const f=fixture(),own=await intake(f,'cancelled-scratch');
 const path='/api/intakes/'+own.id;
 const start={key:'scratch-start',workspace:'/scratch/cancelled',engine:'shell',machine_id:'h1',override_reason:'Synthetic cancellation test'};
 assert.equal((await f.call(path+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='claimed' WHERE operation_id=?").run(saga.operation_id);
 const archive={key:'archive-scratch',status:'archived',archive_reason:'cancelled',note:'Cancelled before dispatch'};
 const blocked=await f.call(path,'PATCH',archive);
 assert.equal(blocked.status,409);
 assert.equal((await body(blocked)).error,'intake_active');
 assert.equal((await f.call('/_internal/stopped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,reason:'stop_confirmed',
  native_id:null,no_dispatch:true,observed_at:Date.now()})).status,200);
 assert.equal((await f.call(path,'PATCH',archive)).status,200);
 assert.equal(f.sql.prepare('SELECT status FROM intakes WHERE id=?').get(own.id)!.status,'archived');
});
test('pre-claim host launch refusal fails clearly and is not silently re-offered',async()=>{
 const f=fixture(),own=await intake(f,'host-launch-refused'),start={key:'host-refused-first',workspace:'relay',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert.equal(saga.state,'offered');assert.equal(saga.native_id,null);
 const response=await f.call('/_internal/reaped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:null,reason:'host_launch_refused',
  failure_reason:'workspace_label_unavailable',launch_failed:true,observed_at:Date.now()});
 assert.equal(response.status,200);const receipt=await body(response);
 assert.equal(receipt.failed,true);assert.equal(receipt.reason,'host_launch_refused');
 const intakeRow=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any,proof=JSON.parse(intakeRow.final_evidence_json);
 assert.equal(intakeRow.status,'failed');assert.equal(proof.launch_failed,true);assert.equal(proof.native_id_absent,true);
 assert.equal(proof.failure_reason,'workspace_label_unavailable');assert.equal(proof.session_id,saga.session_id);
 const history=await body(await f.call('/api/intakes/'+own.id+'/history'));
 assert(history.events.some((event:any)=>event.kind==='session_launch_failed'&&event.body.failure_reason==='workspace_label_unavailable'));
 const retry=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'host-refused-retry'});
 assert.equal(retry.status,201,JSON.stringify(await retry.clone().json()));
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).n,2);
});

test('intake 7051a7c4: controlled host_gh_auth_unavailable refusal is auto-requeued, not parked as launch_failed',async()=>{
 const routes=[
  {id:'gh-sol',engine:'codex',model:'gh-sol-model',effort:'medium',account_id:'codex',weight:1e6,capabilities:[],enabled:true},
  {id:'gh-terra',engine:'codex',model:'gh-terra-model',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
 ];
 const random=Math.random;Math.random=()=>0;
 try{
 const f=fixture({modelCandidates:routes}),own=await intake(f,'gh-gate-refused');
 // Unpinned engine start: the picker chooses, so recovery may fall back.
 const start={key:'gh-refused-first',workspace:'/tmp/synthetic-gh-refused',engine:'codex',effort:'medium'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert.equal(JSON.parse(saga.routing_json).completion_contract,true);
 assert.equal(JSON.parse(saga.routing_json).policy_id,'gh-sol');
 f.sql.prepare("UPDATE dispatch_sagas SET state='offered' WHERE operation_id=?").run(saga.operation_id);
 const response=await f.call('/_internal/reaped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:null,reason:'host_launch_refused',
  failure_reason:'host_gh_auth_unavailable',launch_failed:true,observed_at:Date.now()});
 assert.equal(response.status,200);
 const receipt=await body(response);
 assert.equal(receipt.failed,true);assert.equal(receipt.failure_reason,'host_gh_auth_unavailable');
 const failed=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any,proof=JSON.parse(failed.final_evidence_json);
 assert.equal(failed.status,'failed');
 assert.equal(proof.launch_failed,true);assert.equal(proof.native_id_absent,true);
 assert.equal(proof.failure_reason,'host_gh_auth_unavailable');
 assert.equal(proof.completion,undefined,'a host-gate refusal must not park completion.controlled on a controlled intake');
 assert.equal(typeof proof.auto_retry?.next_action_at,'number');
 const history=await body(await f.call('/api/intakes/'+own.id+'/history'));
 assert(history.events.some((event:any)=>event.kind==='engine_preflight_failed'&&event.body.reason==='host_gh_auth_unavailable'));
 // The failed-intake retry pass picks the intake up once its backoff is due.
 f.sql.prepare('UPDATE dispatch_sagas SET updated_at=updated_at-61000 WHERE intake_id=?').run(own.id);
 f.sql.prepare("UPDATE intakes SET final_evidence_json=json_set(final_evidence_json,'$.auto_retry.next_action_at',json_extract(final_evidence_json,'$.auto_retry.next_action_at')-61000),updated_at=updated_at-61000 WHERE id=?").run(own.id);
 await f.project.alarm();
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).n,2);
 const retryEvents=(await body(await f.call('/api/intakes/'+own.id+'/history'))).events.filter((event:any)=>event.kind==='task_retry_started');
 assert.equal(retryEvents.length,1);assert.equal(retryEvents[0].body.attempt,1);
 const retry=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=? AND session_id!=?').get(own.id,saga.session_id) as any;
 assert.deepEqual(JSON.parse(retry.routing_json).exclude_policy_ids,['gh-sol']);
 assert.equal(JSON.parse(retry.launch_spec_json).engine,'codex');
 }finally{Math.random=random;}
});

test('unconfirmed custody composes real Machine and Project until qualified STOP releases once',async()=>{
 const database=new DatabaseSync(':memory:'),sockets:any[]=[];
 const context:any={storage:{sql:{exec(query:string,...args:any[]){const s=database.prepare(query);return{toArray:()=>s.columns().length?s.all(...args):(s.run(...args),[])};}},
  transactionSync(fn:()=>unknown){database.exec('BEGIN');try{const r=fn();database.exec('COMMIT');return r;}catch(e){database.exec('ROLLBACK');throw e;}},
  async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){}},blockConcurrencyWhile:(fn:()=>unknown)=>Promise.resolve(fn()),getWebSockets:()=>sockets};
 let machine:MachineDO;
 const f=fixture({machineFetch:r=>machine.fetch(r)});
 machine=new MachineDO(context,{CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,revoked:true})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(r:Request)=>f.project.fetch(r)})}} as any);
 const own=await intake(f,'custody-composed');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'custody-start',workspace:'relay',engine:'shell',machine_id:'h1'})).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'custody'}),send:(_v:string)=>{}};
 sockets.push(socket);
 await machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:saga.session_id,epoch:saga.epoch}));
 const machineActor={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report','machine:heartbeat']};
 const call=(path:string,value:unknown,actor:any=machineActor)=>machine.fetch(new Request('https://machine.test'+path,{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},body:JSON.stringify(value)}));
 const native='11111111-2222-4333-8444-555555555555';
 assert.equal((await call('/api/sessions/'+saga.session_id+'/started',{operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:native})).status,201);
 const stopPath='/api/sessions/'+saga.session_id+'/commands';
 const first=await body(await call(stopPath,{key:'first-stop',kind:'stop',reason:'custody test'},admin));
 assert(first.command);
 assert.equal((await call('/api/heartbeat',{labels:[],engines:['shell'],capabilities:['headless'],native_sessions:[{session_id:saga.session_id,native_id:native,phase:'missing',last_activity_at:null,exit_code:null,containment_empty:false}]})).status,200);
 assert.equal((await call(stopPath+'/'+first.command.id+'/ack',{epoch:saga.epoch,result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'}})).status,200);
 assert.equal((database.prepare('SELECT state FROM sessions WHERE id=?').get(saga.session_id) as any).state,'running');
 assert.equal((f.sql.prepare('SELECT state FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).state,'running');
 assert.equal(f.capReleases.length,0);
 const rejected=await f.call('/_internal/reaped','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,native_id:native,reason:'native_process_absent',stopped:false,unconfirmed:true,reaped:true,observed_at:Date.now()});
 assert.equal(rejected.status,400);assert.equal(f.capReleases.length,0);
 const later=await body(await call(stopPath,{key:'later-qualified-stop',kind:'stop',reason:'custody test'},admin));assert(later.command);
 const proof={epoch:saga.epoch,result:{stopped:true,evidence:'native_exit',native_id:native}};
 assert.equal((await call(stopPath+'/'+later.command.id+'/ack',proof)).status,200);
 assert.equal((await call(stopPath+'/'+later.command.id+'/ack',proof)).status,200);
 assert.equal((database.prepare('SELECT state FROM sessions WHERE id=?').get(saga.session_id) as any).state,'stopped');
 assert.equal((f.sql.prepare('SELECT state FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).state,'complete');
 assert.equal(f.capReleases.length,1);assert.equal(f.capReleases[0].session_id,saga.session_id);
});

test('an expired unclaimed offer terminates the attempt and schedules a bounded machine-fallback retry',async()=>{
 const f=fixture(),own=await intake(f,'expired-offer-stop'),start={key:'expired-offer-stop',workspace:'/tmp/synthetic-expired-stop',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const expiredAt=Date.now()-1000,proof={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,
  session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,proof_kind:'offer-expired-unclaimed',
  offer_expires_at:expiredAt,observed_at:expiredAt+1};
 const result=await f.call('/_internal/requeue','POST',proof);
 assert.equal(result.status,200);assert.equal((await body(result)).retry_scheduled,false);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id) as any;
 assert.equal(saga.state,'complete');assert.equal(saga.attempt,0);assert.equal(saga.last_reason,'host_no_response');
 const intakeRow=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
 assert.equal(intakeRow.status,'failed');assert.equal(JSON.parse(intakeRow.final_evidence_json).reason,'host_no_response');
 const calls=f.machineCalls.length;
 await f.project.alarm();
 assert.equal(f.machineCalls.length,calls,'the retry waits for its backoff step instead of reserving at once');
 assert.notEqual(f.getAlarm(),null,'the failed offer is retried bounded: Hub schedules the retry alarm');
});

test('session admission checks the current saga without quota or account-capacity reads',async()=>{
 const f=fixture(),own=await intake(f,'admission-binding'),start={key:'admission-binding',workspace:'/tmp/synthetic-admission',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert([201,202].includes((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status));
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const admission=await f.call('/_internal/admission','POST',{operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch});
 assert.equal(admission.status,200);const view=await body(admission);assert.equal(view.launch_allowed,true);assert.equal(view.model,'shell');
 assert.deepEqual(f.accountCalls,[],'launch admission must not read quota or reserve account capacity');
 assert.equal((await f.call('/_internal/admission','POST',{operation_id:saga.attempt_operation_id,session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch+1})).status,409);
});
test('qualified admitted launch failure binds actual native exit without fabricating started or a nonzero exit',async()=>{
 const f=fixture(),own=await intake(f,'launch-failed'),start={key:'failed-launch',workspace:'/tmp/synthetic-abort',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 await f.call('/api/intakes/'+own.id+'/start','POST',start);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any,project=f.project as any;
 project.db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",first.operation_id);
 const binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,native_id:'33333333-3333-4333-8333-333333333333',exit_code:0,native_exit_confirmed:true,launch_failed:true};
 const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:binding.native_id,tag:'task-hub2-'+first.session_id,workspace:start.workspace},native_exit:{code:0}};
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence:{...evidence,containment_empty:false}})).status,400);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence:{...evidence,native_identity:{...evidence.native_identity,workspace:'/foreign'}}})).status,400);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,launch_failed:false,evidence})).status,404);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence})).status,200);
 const failed=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;assert.equal(failed.status,'failed');assert.equal(JSON.parse(failed.final_evidence_json).exit_code,0);assert.equal(JSON.parse(failed.final_evidence_json).launch_failed,true);
 assert.equal((f.sql.prepare("SELECT COUNT(*) AS n FROM intake_events WHERE task_id=? AND kind='native_session_started'").get(own.id) as any).n,0);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence})).status,200);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence:{...evidence,extra:'changed'}})).status,409);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,launch_failed:false,evidence})).status,409);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'after-abort'})).status<300,true);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,evidence})).status,200);
 assert.equal((f.sql.prepare('SELECT status FROM intakes WHERE id=?').get(own.id) as any).status,'queued');
});
test('late successful native exit is failed, replay-bound, and eligible for retry',async()=>{
 const f=fixture(),own=await intake(f,'late-zero-exit'),start={key:'deadline-start',workspace:'/tmp/synthetic-deadline',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 await f.call('/api/intakes/'+own.id+'/start','POST',start);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any,project=f.project as any;
 project.db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",first.operation_id);
 const native='44444444-4444-4444-8444-444444444444',binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,native_id:native};
 assert.equal((await f.call('/_internal/started','POST',binding)).status,201);
 const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+first.session_id,workspace:start.workspace},native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:Date.now()-1,exceeded:true}};
 const receipt={...binding,exit_code:0,native_exit_confirmed:true,evidence};
 assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200);
 const failed=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;assert.equal(failed.status,'failed');assert.equal(JSON.parse(failed.final_evidence_json).exit_code,0);assert.equal(JSON.parse(failed.final_evidence_json).native_deadline.exceeded,true);
 assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200);
 assert.equal((await f.call('/_internal/finish','POST',{...receipt,evidence:{...evidence,native_deadline:{...evidence.native_deadline,exceeded:false}}})).status,409);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'after-deadline-failure'})).status<300,true);
 const retried=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;assert.notEqual(retried.session_id,first.session_id);assert.equal(retried.status,'queued');assert.equal(retried.final_evidence_json,null);
});
test('signal-only native exit preserves raw tombstone and derives a negative failed exit code',async()=>{
 const f=fixture(),own=await intake(f,'signal-exit'),start={key:'signal-start',workspace:'/tmp/synthetic-signal',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 await f.call('/api/intakes/'+own.id+'/start','POST',start);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any,project=f.project as any;
 project.db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",first.operation_id);
 const native='55555555-5555-4555-8555-555555555555',binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch,native_id:native};
 assert.equal((await f.call('/_internal/started','POST',binding)).status,201);
 const now=Date.now(),evidence={source:'aplexer_retirement',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+first.session_id,workspace:start.workspace},native_deadline:{deadline_ms:now+60_000,exceeded:false},native_exit:{code:null,signal:1,exited_at_ms:now+1}};
 const receipt={...binding,exit_code:-1,native_exit_confirmed:true,evidence};
 assert.equal((await f.call('/_internal/finish','POST',{...receipt,exit_code:0})).status,400,'signal evidence cannot become exit zero');
 assert.equal((await f.call('/_internal/finish','POST',{...receipt,evidence:{...evidence,native_exit:{...evidence.native_exit,signal:0}}})).status,400,'invalid signal cannot normalize');
 assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200);
 const failed=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any,proof=JSON.parse(failed.final_evidence_json);
 assert.equal(failed.status,'failed');assert.equal(proof.exit_code,-1);assert.deepEqual(proof.native_exit,evidence.native_exit);
 assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200,'exact signal receipt replay');
 assert.equal((await f.call('/_internal/finish','POST',{...receipt,evidence:{...evidence,native_exit:{...evidence.native_exit,signal:2}}})).status,400,'changed raw signal cannot reuse normalized code');
});
test('failed intake can retry without qualified failure proof once prior saga is complete',async()=>{
 const f=fixture(),own=await intake(f,'timeout-retry-proof'),start={key:'timeout-proof-first',workspace:'/tmp/synthetic-timeout-proof',engine:'shell',machine_id:'h1',override_reason:'Synthetic semantic test'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const prior=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='claimed' WHERE operation_id=?").run(prior.operation_id);
 const failed=await f.call('/_internal/reaped','POST',{operation_id:prior.operation_id,attempt_operation_id:prior.attempt_operation_id,
  session_id:prior.session_id,machine_id:prior.machine_id,epoch:prior.epoch,native_id:null,reason:'launch_timeout_no_native',
  launch_failed:true,observed_at:Date.now()});
 assert.equal(failed.status,200,JSON.stringify(await failed.clone().json()));
 const intakeRow=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any,proof=JSON.parse(intakeRow.final_evidence_json);
 assert.equal(intakeRow.status,'failed');assert.equal(prior.native_id,null);
 f.sql.prepare('UPDATE intakes SET final_evidence_json=? WHERE id=?').run('{}',own.id);
 f.sql.prepare("UPDATE dispatch_sagas SET state='needs_attention' WHERE operation_id=?").run(prior.operation_id);
 const activeRetry=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'incomplete-prior'});
 assert.equal(activeRetry.status,409);assert.equal((await body(activeRetry)).error,'intake_already_assigned');
 f.sql.prepare("UPDATE dispatch_sagas SET state='complete',last_reason='retry_bookkeeping' WHERE operation_id=?").run(prior.operation_id);
 const retried=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'timeout-proof-retry'});
 assert.equal(retried.status,201,JSON.stringify(await retried.clone().json()));
 const rows=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=? ORDER BY created_at,operation_id').all(own.id) as any[];
 const priorAfterRetry=rows.find(row=>row.operation_id===prior.operation_id),retrySaga=rows.find(row=>row.operation_id!==prior.operation_id);
 assert.equal(rows.length,2);assert.equal(priorAfterRetry.state,'complete');
 assert.equal(priorAfterRetry.last_reason,'retry_bookkeeping');assert.equal(priorAfterRetry.native_id,null);assert.notEqual(retrySaga.session_id,prior.session_id);
 const history=await body(await f.call('/api/intakes/'+own.id+'/history'));
 assert(history.events.some((event:any)=>event.kind==='session_launch_failed'&&event.body.reason==='launch_timeout_no_native'));
});

test('operator shell start needs no reason but requires a connected host',async()=>{
 for(const connected of [true,false])for(const explicitMachine of [true,false]){
  const f=fixture({connected}),own=await intake(f,'shell-connected');
  const result=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'shell-connected',workspace:'relay',engine:'shell',...(explicitMachine?{machine_id:'h1'}:{})});
  assert.equal(result.status,connected?201:503,JSON.stringify(await result.clone().json()));
  if(!connected){const resultBody=await body(result);assert.equal(resultBody.error,'no_connected_host');assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get().n,0);}
 }
});

test('operator shell start refuses a connected machine without shell before dispatch',async()=>{
 const f=fixture({machineEngines:['antigravity','claude','codex']}),own=await intake(f,'shell-not-advertised');
 const result=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'no-shell',workspace:'relay',engine:'shell',machine_id:'h1'});
 assert.equal(result.status,503);
 assert.equal((await body(result)).error,'engine_not_advertised');
 assert(!f.machineCalls.includes('/_internal/reserve'));
});

test('start purpose is validated and bound to launch and idempotency',async()=>{
 const f=fixture(),own=await intake(f,'purpose'),start={key:'purpose-start',workspace:'/tmp/synthetic-purpose',engine:'shell',machine_id:'h1',override_reason:'Synthetic purpose test'};
 for(const purpose of [null,'Review',false]){
  const refused=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,purpose});
  assert.equal(refused.status,400);assert.equal((await body(refused)).error,'invalid_purpose');
 }
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert.equal(JSON.parse(saga.launch_spec_json).purpose,'implement');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{...start,purpose:'implement'})).status,200);
 const conflict=await f.call('/api/intakes/'+own.id+'/start','POST',{...start,purpose:'review'});
 assert.equal(conflict.status,409);assert.equal((await body(conflict)).error,'idempotency_conflict');
});

test('project starts enforce explicit think-only capability outside thinking while ordinary Carbon starts succeed',async()=>{
 const thinkOnlyCarbon={id:'antigravity-carbon-medium',engine:'antigravity',model:'gemini-4-carbon-medium',effort:'medium',account_id:'gemini',weight:1,capabilities:['think-only'],enabled:true};
 for(const purpose of [undefined,'fix','implement','review']){
  const key=`carbon-think-only-${purpose||'omitted'}`,f=fixture({modelCandidates:[thinkOnlyCarbon]}),own=await intake(f,key);
  const response=await f.call('/api/intakes/'+own.id+'/start','POST',{key,workspace:'/tmp/synthetic-carbon-purpose',model:'gemini-4-carbon-medium',override_reason:'Synthetic think-only boundary test',...(purpose?{purpose}:{})});
  const result=await body(response);
  assert.equal(response.status,400,JSON.stringify(result));
  assert.deepEqual(result,{error:'think_only_model_requires_think_purpose'});
  assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,0);
  assert.equal(f.machineCalls.length,0);
 }
 const ordinaryCarbon={...thinkOnlyCarbon,capabilities:[]};
 const f=fixture({modelCandidates:[ordinaryCarbon],machineEngines:['antigravity']}),own=await intake(f,'carbon-ordinary');
 const ok=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'carbon-ordinary',workspace:'/tmp/synthetic-carbon-purpose',model:'gemini-4-carbon-medium',override_reason:'Ordinary Carbon start',purpose:'implement'});
 assert.equal(ok.status,201,JSON.stringify(await body(ok)));
});

test('project starts enforce Astra purpose even through non-Astra policy ids',async()=>{
 const astra={id:'review-route',engine:'codex',model:'gpt-6-astra',effort:'medium',account_id:'codex',weight:1,capabilities:['review-only'],enabled:true};
 for(const purpose of [undefined,'fix','implement','review','think']){
  const f=fixture({modelCandidates:[astra]}),own=await intake(f,'astra-purpose');
  const response=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'astra-purpose',workspace:'/tmp/synthetic-purpose',model:'review-route',override_reason:'Synthetic review test',purpose});
  if(purpose==='review'||purpose==='think'){
   assert.equal(response.status,201,JSON.stringify(await body(response)));
   const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
   assert.equal(JSON.parse(saga.launch_spec_json).purpose,purpose);
  }else{
   assert.equal(response.status,400);assert.equal((await body(response)).error,'astra_not_for_implementation');
  }
 }
});
test('a superseded intake closes with its replacement and note; a busy intake names the session to stop',async()=>{
 const f=fixture(),old=await intake(f,'superseded-old');
 const closed=await f.call('/api/intakes/'+old.id,'POST',{key:'supersede-1',status:'cancelled',superseded_by:'abf8e6d2-00f5-49b8-89df-d4eeaef444cf',reason:'start failed, work moved',note:'worktree kept'});
 assert.equal(closed.status,200,JSON.stringify(await closed.clone().json()));
 assert.equal((await body(await f.call('/api/intakes/'+old.id))).intake.status,'archived');
 const history=await body(await f.call('/api/intakes/'+old.id+'/history'));
 assert(history.events.some((e:any)=>e.body.note==='superseded by abf8e6d2-00f5-49b8-89df-d4eeaef444cf: start failed, work moved: worktree kept'));
 assert.equal((await f.call('/api/intakes/'+old.id,'POST',{key:'supersede-bad',status:'cancelled',superseded_by:'../x'})).status,400);
 const busy=await intake(f,'busy-intake'),start={key:'busy-first',workspace:'/tmp/synthetic-busy',engine:'shell',machine_id:'h1'};
 assert.equal((await f.call('/api/intakes/'+busy.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT session_id FROM dispatch_sagas WHERE intake_id=?').get(busy.id) as any;
 const again=await f.call('/api/intakes/'+busy.id+'/start','POST',{...start,key:'busy-second'}),refusal=await body(again);
 assert.equal(again.status,409);assert.equal(refusal.error,'intake_already_assigned');
 assert.match(refusal.detail,new RegExp('hub sessions stop '+saga.session_id));
});
test('project intake pages clamp to 50 rows and follow the cursor under either spelling',async()=>{
 const f=fixture();for(let i=0;i<53;i++)await intake(f,'page-'+String(i).padStart(2,'0'));
 const first=await body(await f.call('/api/intakes?project=org/a&limit=100'));
 assert.equal(first.items.length,50);assert.ok(first.next);
 const viaCursor=await body(await f.call('/api/intakes?project=org/a&limit=100&cursor='+encodeURIComponent(first.next)));
 const viaAfter=await body(await f.call('/api/intakes?project=org/a&limit=100&after='+encodeURIComponent(first.next)));
 assert.equal(viaCursor.items.length,3);assert.equal(viaCursor.next,null);
 assert.deepEqual(viaAfter.items.map((i:any)=>i.id),viaCursor.items.map((i:any)=>i.id));
 assert.equal(new Set([...first.items,...viaCursor.items].map((i:any)=>i.id)).size,53);
 assert.equal((await f.call('/api/intakes?project=org/a&limit=101')).status,400);
});
test('discard archives only an untouched open intake and is fenced against any work',async()=>{
 const f=fixture(),history=async(id:string)=>(await body(await f.call('/api/intakes/'+id+'/history'))).events,status=async(id:string)=>(await body(await f.call('/api/intakes/'+id))).intake.status;
 const unused=await intake(f,'discard-unused');
 const done=await f.call('/api/intakes/'+unused.id+'/discard','POST',{key:'discard-1',reason:'start refused: invalid_model'});
 assert.equal(done.status,200);assert.deepEqual(await body(done),{discarded:true,intake:{id:unused.id,status:'archived'}});
 assert.equal(await status(unused.id),'archived');
 assert((await history(unused.id)).some((e:any)=>e.kind==='intake_updated'&&e.body.note==='start refused: invalid_model'&&e.body.status==='archived'));
 const replay=await body(await f.call('/api/intakes/'+unused.id+'/discard','POST',{key:'discard-1',reason:'start refused: invalid_model'}));
 assert.equal(replay.discarded,true);assert.equal(replay.duplicate,true);
 assert.equal((await history(unused.id)).filter((e:any)=>e.kind==='intake_updated').length,1);
 assert.equal((await f.call('/api/intakes/'+unused.id+'/discard','POST',{key:'discard-2',reason:'again'})).status,409,'an archived intake is not open');

 const started=await intake(f,'discard-started'),start={key:'discard-start',workspace:'/tmp/synthetic-discard',engine:'shell',machine_id:'h1'};
 assert.equal((await f.call('/api/intakes/'+started.id+'/start','POST',start)).status,201);
 const busy=await f.call('/api/intakes/'+started.id+'/discard','POST',{key:'discard-busy',reason:'start refused: x'});
 assert.equal(busy.status,409);assert.equal((await body(busy)).error,'intake_in_use');assert.equal(await status(started.id),'queued');

 const reviewed=await intake(f,'discard-reviewed');
 f.sql.prepare("UPDATE intakes SET status='completed-awaiting-review' WHERE id=?").run(reviewed.id);
 assert.equal((await f.call('/api/intakes/'+reviewed.id+'/discard','POST',{key:'discard-reviewed',reason:'start refused: x'})).status,409);
 assert.equal(await status(reviewed.id),'completed-awaiting-review','finished work is never accepted or archived by a discard');

 const failed=await intake(f,'discard-failed');
 f.sql.prepare("UPDATE intakes SET status='failed',session_id='old-session',assigned_machine_id='h1' WHERE id=?").run(failed.id);
 assert.equal((await f.call('/api/intakes/'+failed.id+'/discard','POST',{key:'discard-failed',reason:'start refused: x'})).status,409);
 assert.equal(await status(failed.id),'failed');

 const reopened=await intake(f,'discard-reopened');
 f.sql.prepare('UPDATE intakes SET session_id=? WHERE id=?').run('earlier-session',reopened.id);
 assert.equal((await f.call('/api/intakes/'+reopened.id+'/discard','POST',{key:'discard-reopened',reason:'start refused: x'})).status,409,'open again after earlier work');

 const noted=await intake(f,'discard-noted');
 assert.equal((await f.call('/api/intakes/'+noted.id+'/append','POST',{key:'note-1',note:'operator context'})).status,201);
 assert.equal((await f.call('/api/intakes/'+noted.id+'/discard','POST',{key:'discard-noted',reason:'start refused: x'})).status,409);
 assert.equal(await status(noted.id),'open');

 const fresh=await intake(f,'discard-authz');
 assert.equal((await f.call('/api/intakes/'+fresh.id+'/discard','POST',{key:'discard-foreign',reason:'x'},{id:'agent:x',kind:'agent',resource_id:'other',scopes:['intake:write']})).status,403);
 assert.equal((await f.call('/api/intakes/'+fresh.id+'/discard','POST',{key:'discard-empty',reason:' '})).status,400);
 assert.equal((await f.call('/api/intakes/missing/discard','POST',{key:'discard-missing',reason:'x'})).status,404);
 assert.equal(await status(fresh.id),'open');
});
test('a start racing a discard leaves exactly one outcome: used intakes stay, discarded intakes refuse the start',async()=>{
 const f=fixture(),start={workspace:'/tmp/synthetic-race',engine:'shell',machine_id:'h1'};
 const first=await intake(f,'race-start-first');
 assert.equal((await f.call('/api/intakes/'+first.id+'/start','POST',{...start,key:'race-start-1'})).status,201);
 assert.equal((await f.call('/api/intakes/'+first.id+'/discard','POST',{key:'race-discard-1',reason:'start refused: x'})).status,409);
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(first.id) as any).n,1);
 const second=await intake(f,'race-discard-first');
 assert.equal((await f.call('/api/intakes/'+second.id+'/discard','POST',{key:'race-discard-2',reason:'start refused: x'})).status,200);
 const late=await f.call('/api/intakes/'+second.id+'/start','POST',{...start,key:'race-start-2'});
 assert.equal(late.status,409);assert.equal((await body(late)).error,'intake_already_assigned');
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(second.id) as any).n,0);
});


test('late qualified exit preserves timeout failure and cannot overwrite a retry intake',async()=>{
 for(const retryBeforeReceipt of [false,true]){
  const f=fixture(),own=await intake(f,'late-abort-'+retryBeforeReceipt);
  const start={key:'late-abort',workspace:'/tmp/synthetic-late-abort',engine:'shell',machine_id:'h1'};
  await f.call('/api/intakes/'+own.id+'/start','POST',start);
  const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
  (f.project as any).db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",first.operation_id);
  const binding={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,machine_id:first.machine_id,epoch:first.epoch};
  assert.equal((await f.call('/_internal/reaped','POST',{...binding,native_id:null,reason:'launch_timeout_no_native',launch_failed:true,observed_at:Date.now()})).status,200);
  if(retryBeforeReceipt)assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{...start,key:'late-abort-retry'})).status,201);
  const native='33333333-3333-4333-8333-333333333333';
  const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+first.session_id,workspace:start.workspace},native_exit:{code:0}};
  const receipt={...binding,native_id:native,exit_code:0,native_exit_confirmed:true,launch_failed:true,evidence};
  assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200);
  assert.equal((await f.call('/_internal/finish','POST',receipt)).status,200);
  const current=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
  assert.equal(current.status,retryBeforeReceipt?'queued':'failed');
  if(!retryBeforeReceipt){
   const proof=JSON.parse(current.final_evidence_json);
   assert.equal(proof.reason,'launch_timeout_no_native');assert.equal(proof.exit_code,0);
   assert.equal(proof.native_exit_confirmed,true);assert.equal(proof.native_id_absent,false);
  }else assert.notEqual(current.session_id,first.session_id);
  assert.equal((await f.call('/_internal/finish','POST',{...receipt,evidence:{...evidence,changed:true}})).status,409);
 }
});


test('late exit forwards the timeout before completion when the first timeout transport fails',async()=>{
 const database=new DatabaseSync(':memory:');
 let alarm:number|null=null;
 const machineContext:any={
  id:{toString:()=> 'h1'},
  storage:{
   sql:{exec(query:string,...args:any[]){
    const statement=database.prepare(query);
    const rows=statement.columns().length?statement.all(...args):(statement.run(...args),[]);
    return {toArray:()=>rows};
   }},
   transactionSync(callback:()=>unknown){
    database.exec('BEGIN');
    try{const result=callback();database.exec('COMMIT');return result;}
    catch(error){database.exec('ROLLBACK');throw error;}
   },
   async getAlarm(){return alarm;},async setAlarm(at:number){alarm=at;},async deleteAlarm(){alarm=null;},
  },
  blockConcurrencyWhile:(callback:()=>unknown)=>Promise.resolve(callback()),getWebSockets:()=>[],
 };
 let machine:MachineDO;
 const f=fixture({machineFetch:request=>machine.fetch(request)});
 let timeoutFailures=1;
 const delivered:string[]=[];
 const environment:any={
  CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,revoked:true})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:async(request:Request)=>{
   const path=new URL(request.url).pathname;
   if(path==='/_internal/reaped'&&timeoutFailures-->0){delivered.push('timeout-failed');return Response.json({error:'unavailable'},{status:503});}
   delivered.push(path);
   return f.project.fetch(request);
  }})},
 };
 machine=new MachineDO(machineContext,environment);
 const own=await intake(f,'late-exit-ordering');
 await f.call('/api/intakes/'+own.id+'/start','POST',{key:'late-exit-ordering',workspace:'/tmp/synthetic-late-order',engine:'shell',machine_id:'h1'});
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert(saga);
 const started=Date.now()-120_000;
 const machineDb=(machine as any).db;
 machineDb.run("UPDATE sessions SET state='claimed',updated_at=?,created_at=? WHERE id=?",started,started,saga.session_id);
 machineDb.run('INSERT INTO launch_admissions VALUES(?,?,?,?)',saga.attempt_operation_id,saga.session_id,saga.epoch,started);
 (f.project as any).db.run("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?",saga.operation_id);
 const machineActor={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report']};
 const call=(path:string,body:unknown)=>machine.fetch(new Request('https://machine.test'+path,{
  method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(machineActor)},body:JSON.stringify(body)}));
 await call('/_internal/reap',{dry_run:false});
 assert(delivered.includes('timeout-failed'));
 const launch=JSON.parse(saga.launch_spec_json),native='33333333-3333-4333-8333-333333333333';
 const evidence={source:'aplexer_status',containment_empty:true,
  native_identity:{id:native,tag:'task-hub2-'+saga.session_id,workspace:launch.workspace},
  native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:started+launch.timeout_seconds*1000,exceeded:false}};
 const receipt={operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:native,exit_code:0,native_exit_confirmed:true,launch_failed:true,evidence};
 const response=await call('/api/sessions/'+saga.session_id+'/finish',receipt);
 assert.equal(response.status,201,await response.text());
 const timeoutIndex=delivered.indexOf('/_internal/reaped'),finishIndex=delivered.indexOf('/_internal/finish');
 assert(timeoutIndex>=0&&finishIndex>timeoutIndex);
 const result=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
 assert.equal(result.status,'failed');
 const proof=JSON.parse(result.final_evidence_json);
 assert.equal(proof.reason,'launch_timeout_no_native');
 assert.equal(proof.native_exit_confirmed,true);assert.equal(proof.native_id,native);assert.equal(proof.exit_code,0);
});

test('legacy census failure retains native uncertainty and exact replay through Project completion',async()=>{
 const f=fixture({lostReleaseFailures:1}),own=await intake(f,'legacy-census');
 const response=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'legacy-start',workspace:'/deleted',engine:'shell',machine_id:'h1'});
 assert.equal(response.status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const receipt={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,
  machine_id:saga.machine_id,intake_id:saga.intake_id,epoch:saga.epoch,native_id:null,reason:'legacy_launch_unobserved',
  failure_kind:'legacy_census_absent',launch_failed:true,native_outcome:'unconfirmed',evidence_digest:'a'.repeat(64),
  evidence:{source:'aplexer_all_registry_census',complete:true,match_count:0,dispatch_provenance:'legacy_unknown',workspace:'/deleted'}};
 assert.equal((await f.call('/_internal/reaped','POST',{...receipt,native_exit_confirmed:true})).status,400);
 const before=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id);
 const beforeIntake=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id);
 const beforeEvents=f.sql.prepare('SELECT * FROM intake_events WHERE task_id=?').all(own.id);
 assert.equal((await f.call('/_internal/reaped','POST',{...receipt,evidence:{...receipt.evidence,workspace:'/wrong-worktree'}})).status,409);
 assert.deepEqual(f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id),before);
 assert.deepEqual(f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id),beforeIntake);
 assert.deepEqual(f.sql.prepare('SELECT * FROM intake_events WHERE task_id=?').all(own.id),beforeEvents);
 assert.equal(f.capReleases.length,0);
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,503);
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 const closed=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
 assert.equal(closed.status,'failed');
 const evidence=JSON.parse(closed.final_evidence_json);
 assert.equal(evidence.native_outcome,'unconfirmed');assert.equal(evidence.native_exit_confirmed,undefined);
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 assert.equal(f.sql.prepare("SELECT COUNT(*) AS n FROM intake_events WHERE kind='session_launch_failed' AND task_id=?").get(own.id).n,1);
 assert.equal((await f.call('/_internal/reaped','POST',{...receipt,evidence_digest:'b'.repeat(64)})).status,409);
});

test('a first legacy failure for an older attempt refuses unavailable Project launch metadata',async()=>{
 const f=fixture(),own=await intake(f,'legacy-history');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'legacy-start',workspace:'/deleted',engine:'shell',machine_id:'h1'})).status,201);
 const first=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET attempt=1,attempt_operation_id=?,state='running',native_id='new-native',machine_id='h2' WHERE operation_id=?")
  .run(first.operation_id+':1',first.operation_id);
 const before=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id);
 const receipt={operation_id:first.operation_id,attempt_operation_id:first.attempt_operation_id,session_id:first.session_id,
  machine_id:first.machine_id,intake_id:first.intake_id,epoch:first.epoch,native_id:null,reason:'legacy_launch_unobserved',
  failure_kind:'legacy_census_absent',launch_failed:true,native_outcome:'unconfirmed',evidence_digest:'a'.repeat(64),
  evidence:{source:'aplexer_all_registry_census',complete:true,match_count:0,dispatch_provenance:'legacy_unknown',workspace:'/deleted'}};
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,409);
 assert.deepEqual(f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(first.operation_id),before);
 assert.equal(f.capReleases.length,0);
 assert.equal(f.sql.prepare("SELECT body_json FROM intake_events WHERE kind='session_launch_failed' AND task_id=?").get(own.id),undefined);
});

test('legacy uncertainty enriches an already timed-out exact saga without reopening or losing old failure evidence',async()=>{
 const f=fixture(),own=await intake(f,'legacy-late');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'legacy-late',workspace:'/deleted',engine:'shell',machine_id:'h1'})).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const binding={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,intake_id:saga.intake_id};
 assert.equal((await f.call('/_internal/reaped','POST',{...binding,native_id:null,reason:'launch_timeout_no_native',launch_failed:true,observed_at:Date.now()})).status,200);
 const receipt={...binding,native_id:null,reason:'legacy_launch_unobserved',failure_kind:'legacy_census_absent',
  launch_failed:true,native_outcome:'unconfirmed',evidence_digest:'a'.repeat(64),
  evidence:{source:'aplexer_all_registry_census',complete:true,match_count:0,dispatch_provenance:'legacy_unknown',workspace:'/deleted'}};
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 const current=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any;
 assert.equal(current.state,'complete');assert.equal(current.last_reason,'launch_timeout_no_native');
 const task=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
 assert.equal(task.status,'failed');assert.equal(JSON.parse(task.final_evidence_json).legacy_launch_recovery.native_outcome,'unconfirmed');
 const events=f.sql.prepare("SELECT body_json FROM intake_events WHERE task_id=? AND kind='session_launch_failed'").all(own.id) as any[];
 assert.equal(events.length,2);
 assert(events.some(event=>JSON.parse(event.body_json).reason==='launch_timeout_no_native'));
});

test('late legacy failure cannot overwrite a retry intake and remains replayable after the retry',async()=>{
 const f=fixture(),own=await intake(f,'legacy-retry');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'legacy-retry',workspace:'/deleted',engine:'shell',machine_id:'h1'})).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const receipt={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,intake_id:saga.intake_id,
  native_id:null,reason:'legacy_launch_unobserved',failure_kind:'legacy_census_absent',
  launch_failed:true,native_outcome:'unconfirmed',evidence_digest:'a'.repeat(64),
  evidence:{source:'aplexer_all_registry_census',complete:true,match_count:0,dispatch_provenance:'legacy_unknown',workspace:'/deleted'}};
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 f.sql.prepare("UPDATE intakes SET session_id='new-session',assigned_machine_id='h2',status='running',final_evidence_json=? WHERE id=?")
  .run(JSON.stringify({new_evidence:'preserve me'}),own.id);
 const newer=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id);
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 assert.deepEqual(f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id),newer);

 // First delivery can also arrive only after the manual retry.
 const key='legacy-unobserved:'+saga.attempt_operation_id+':'+saga.epoch;
 f.sql.prepare('DELETE FROM intake_events WHERE task_id=? AND event_key=?').run(own.id,key);
 assert.equal((await f.call('/_internal/reaped','POST',receipt)).status,200);
 assert.deepEqual(f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id),newer);
 const event=f.sql.prepare('SELECT body_json FROM intake_events WHERE task_id=? AND event_key=?').get(own.id,key) as any;
 assert.equal(JSON.parse(event.body_json).historical,true);
});

test('real Machine to Project legacy reports enrich stopped null-ID attempts without replacing terminal evidence',async()=>{
 for(const reason of ['stop_confirmed','dead','idle']){
  const database=new DatabaseSync(':memory:');
  let alarm:number|null=null;
  const context:any={storage:{
   sql:{exec(query:string,...args:any[]){
    const statement=database.prepare(query);
    return {toArray:()=>statement.columns().length?statement.all(...args):(statement.run(...args),[])};
   }},
   transactionSync(callback:()=>unknown){
    database.exec('BEGIN');
    try{const value=callback();database.exec('COMMIT');return value;}catch(error){database.exec('ROLLBACK');throw error;}
   },
   async getAlarm(){return alarm;},async setAlarm(value:number){alarm=value;},async deleteAlarm(){alarm=null;},
  },blockConcurrencyWhile:(callback:()=>unknown)=>Promise.resolve(callback()),getWebSockets:()=>[]};
  let machine:MachineDO;
  const f=fixture({machineFetch:request=>machine.fetch(request)});
  const revoked:any[]=[];
  machine=new MachineDO(context,{
   CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{
    const request=input instanceof Request?input:new Request(input,init);
    if(new URL(request.url).pathname==='/_worker/revoke')revoked.push(await request.json());
    return Response.json({authorized:true,revoked:true});
   }})},
   PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>f.project.fetch(request)})},
  } as any);
  const own=await intake(f,'legacy-stopped-'+reason);
  assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'legacy-start-'+reason,workspace:'/deleted/worktree',engine:'shell',machine_id:'h1'})).status,201);
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
  const stopped={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,
   machine_id:saga.machine_id,epoch:saga.epoch,native_id:null,reason,observed_at:Date.now()};
  assert.equal((await f.call(reason==='stop_confirmed'?'/_internal/stopped':'/_internal/reaped','POST',stopped)).status,200);
  const previousSaga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id);
  const previousIntake=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
  database.prepare("UPDATE sessions SET state='stopped',evidence_json=? WHERE id=?")
   .run(JSON.stringify({stopped:true,reason,previous_proof:'retain'}),saga.session_id);
  database.prepare("UPDATE machine_session_operations SET state='stopped' WHERE operation_id=?").run(saga.attempt_operation_id);
  const now=Date.now();
  database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(saga.attempt_operation_id,saga.session_id,saga.epoch,now-100);
  (machine as any).db.cache.clear();
  const receipt={operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:null,launch_failed:true,
   failure_kind:'legacy_census_absent',native_outcome:'unconfirmed',evidence:{source:'aplexer_all_registry_census',
    started_at_ms:now-10,observed_at_ms:now,row_count:77,sha256:'a'.repeat(64),complete:true,match_count:0,
    workspace:'/deleted/worktree',tag:'task-hub2-'+saga.session_id,dispatch_provenance:'legacy_unknown'}};
  const call=()=>machine.fetch(new Request('https://machine.test/api/sessions/'+saga.session_id+'/finish',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({
    id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report']})},body:JSON.stringify(receipt)}));
  assert.equal((await call()).status,200);
  assert.equal((await call()).status,200);
  assert.equal(revoked.length,1);
  const stored=database.prepare('SELECT state,evidence_json FROM sessions WHERE id=?').get(saga.session_id) as any;
  assert.equal(stored.state,'stopped');
  const machineEvidence=JSON.parse(stored.evidence_json);
  assert.equal(machineEvidence.previous_proof,'retain');
  assert.equal(machineEvidence.legacy_launch_recovery.native_outcome,'unconfirmed');
  assert.equal(machineEvidence.native_exit_confirmed,undefined);
  assert.deepEqual(f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id),previousSaga);
  const current=f.sql.prepare('SELECT * FROM intakes WHERE id=?').get(own.id) as any;
  assert.equal(current.status,previousIntake.status);
  const {legacy_launch_recovery,...preserved}=JSON.parse(current.final_evidence_json);
  assert.deepEqual(preserved,JSON.parse(previousIntake.final_evidence_json));
  assert.equal(legacy_launch_recovery.native_outcome,'unconfirmed');
  assert.equal(legacy_launch_recovery.historical,true);
  const outbox=database.prepare("SELECT state FROM machine_outbox WHERE kind='legacy-launch-failure'").get() as any;
  assert.equal(outbox.state,'delivered');
 }
});

test('a lost central draw response replays the same draw before creating a saga',async()=>{
 const candidates=[{id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const f=fixture({modelCandidates:candidates,lostDrawResponse:true}),own=await intake(f,'lost-draw');
 const start={key:'lost-draw',workspace:'/tmp/synthetic-picker'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,500);
 assert.equal(f.collectorSql.prepare('SELECT COUNT(*) AS n FROM picker_draws').get()!.n,1);
 assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get()!.n,0);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,200);
 assert.equal(f.collectorSql.prepare('SELECT total_picks FROM picker_alert_counters').get()!.total_picks,1);
 assert.equal(f.sql.prepare("SELECT COUNT(*) AS n FROM sqlite_master WHERE name='picker_outbox'").get()!.n,0);
 assert.equal(f.sql.prepare('SELECT version FROM hub2_schema').get()!.version,4);
});


test('a real centrally committed draw stays counted when downstream capacity refuses the start',async()=>{
 const candidates=[{id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const f=fixture({modelCandidates:candidates,denyCapacity:true}),own=await intake(f,'capacity-refusal');
 const start={key:'capacity-refusal',workspace:'/tmp/synthetic-picker'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,429);
 assert.equal(f.collectorSql.prepare('SELECT total_picks FROM picker_alert_counters').get()!.total_picks,1);
 assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get()!.n,0);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,429);
 assert.equal(f.collectorSql.prepare('SELECT total_picks FROM picker_alert_counters').get()!.total_picks,1);
});


test('crash after actual capacity acceptance reuses stable operation and session identities on retry',async()=>{
 const candidates=[{id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const f=fixture({modelCandidates:candidates,lostCapResponse:true}),own=await intake(f,'lost-capacity');
 const start={key:'lost-capacity',workspace:'/tmp/synthetic-capacity'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,500);
 const reservation=f.collectorSql.prepare('SELECT operation_id,session_id FROM session_start_reservations').get()!;
 assert(reservation.operation_id);assert(reservation.session_id);assert.notEqual(reservation.operation_id,reservation.session_id);
 assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get()!.n,0);
 f.restart();
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT operation_id,session_id FROM dispatch_sagas').get()!;
 assert.deepEqual({...saga},{...reservation});
 assert.equal(f.collectorSql.prepare('SELECT COUNT(*) AS n FROM session_start_reservations').get()!.n,1);
 assert.equal(f.collectorSql.prepare('SELECT total_picks FROM picker_alert_counters').get()!.total_picks,1);
});

test('a collector SQL failure does not refuse a normally routable Project start',async()=>{
 const candidates=[{id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const f=fixture({modelCandidates:candidates}),own=await intake(f,'observer-failure');
 f.collectorSql.exec("CREATE TRIGGER reject_collector BEFORE INSERT ON picker_draws BEGIN SELECT RAISE(ABORT,'synthetic collector write failure'); END");
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'observer-failure',workspace:'/tmp/synthetic-picker'})).status,201);
 assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get()!.n,1);
 assert.equal(f.collectorSql.prepare('SELECT COUNT(*) AS n FROM picker_draws').get()!.n,0);
});

test('managed Claude selector is immutable, operator-only and never falls back to native',async()=>{
 const cap='managed:hub-claude:opus:medium:v1';
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate],machineCapabilities:['headless','effort:claude',cap]});
 const own=await intake(f,'managed-claude');
 const start={key:'managed-start',workspace:'/tmp/managed-proof',engine:'claude',model:'opus',effort:'medium',
              machine_id:'h1',managed_credential_label:'hub-claude'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const launch=JSON.parse(saga.launch_spec_json),route=JSON.parse(saga.routing_json);
 assert.equal(launch.managed_credential_label,'hub-claude');assert.equal(saga.account_id,'claude');
 assert(route.required_capabilities.includes(cap));
 assert.equal(f.routes.find(draw=>draw.input?.engine==='claude')?.input.managed_credential_label,'hub-claude');
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,200);
 const without={...start};delete (without as any).managed_credential_label;
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',without)).status,409);
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,1);
 assert.equal((f.sql.prepare('SELECT request_digest FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).request_digest,saga.request_digest);
 f.restart();
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,200);
 const failure=await f.call('/_internal/auth-fallback','POST',{operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,
  session_id:saga.session_id,machine_id:saga.machine_id,epoch:saga.epoch,reason:'provider_auth_failed'});
 assert.equal(failure.status,200);
 const after=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any;
 assert.equal(after.attempt,0);assert.equal(JSON.parse(after.launch_spec_json).managed_credential_label,'hub-claude');
 assert.equal(after.state,'complete');
 f.sql.close();f.collectorSql.close();
});

test('managed Claude selector rejects unsupported host and mismatched route without reserving starts',async()=>{
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const variants=[{managed_credential_label:null},{managed_credential_label:'other'}, {engine:'codex'}, {model:'sonnet'},
                 {effort:'max'}, {interactive:true},{with_goal:true}];
 for(const [i,changed] of variants.entries()){
  const f=fixture({modelCandidates:[candidate]}),own=await intake(f,'invalid-managed-'+i);
  const result=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'managed-'+i,workspace:'/tmp/proof',engine:'claude',
   model:'opus',effort:'medium',managed_credential_label:'hub-claude',...changed});
  assert.equal(result.status,400,JSON.stringify(changed));
  assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get() as any).n,0);
  assert(!f.machineCalls.includes('/_internal/reserve'));f.sql.close();f.collectorSql.close();
 }
 const f=fixture({modelCandidates:[candidate]}),own=await intake(f,'unsupported-managed');
 const result=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'managed-unsupported',workspace:'/tmp/proof',engine:'claude',
  model:'opus',effort:'medium',managed_credential_label:'hub-claude'});
 assert.equal((await body(result)).error,'managed_exec_unavailable');
 assert(!f.machineCalls.includes('/_internal/reserve'));f.sql.close();f.collectorSql.close();
});

test('managed Claude selector does not inherit project-only start authority',async()=>{
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate],machineCapabilities:['headless','managed:hub-claude:opus:medium:v1']});
 const own=await intake(f,'managed-non-admin');
 const actor={id:'worker:project-owner',kind:'worker',resource_id:'org/a',scopes:['session:start']};
 const result=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'managed-non-admin',workspace:'/tmp/proof',engine:'claude',
  model:'opus',effort:'medium',managed_credential_label:'hub-claude'},actor);
 assert.equal(result.status,403);assert.equal((await body(result)).error,'forbidden');
 assert(!f.machineCalls.includes('/_internal/reserve'));f.sql.close();f.collectorSql.close();
});

test('ordinary Claude start preserves exact pre-selector request digest',async()=>{
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate]}),own=await intake(f,'native-digest');
 const start={key:'native-digest',workspace:'/tmp/native-digest',engine:'claude',model:'opus',effort:'medium',machine_id:'h1'};
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',start)).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const {createHash}=await import('node:crypto');
 const prior=createHash('sha256').update(JSON.stringify({intake_id:own.id,criteria:['Actual result'],workspace:start.workspace,
  prompt:'Original requested behavior',interactive:false,with_goal:false,timeout_seconds:10800,
  route:{machine_id:'h1',engine:'claude',model:'opus',effort:'medium',override_reason:null,required_capabilities:[],with_goal:false}})).digest('hex');
 assert.equal(saga.request_digest,prior);assert(!Object.hasOwn(JSON.parse(saga.launch_spec_json),'managed_credential_label'));
 f.sql.close();f.collectorSql.close();
});

test('real Project and Machine carry the immutable managed selection only on a qualified socket',async()=>{
 const database=new DatabaseSync(':memory:'),sockets:any[]=[],frames:any[]=[];
 const ctx:any={storage:{sql:{exec(query:string,...args:any[]){const statement=database.prepare(query);
  return{toArray:()=>statement.columns().length?statement.all(...args):(statement.run(...args),[])};}},
  transactionSync(callback:()=>unknown){database.exec('BEGIN');try{const result=callback();database.exec('COMMIT');return result;}
   catch(error){database.exec('ROLLBACK');throw error;}},async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){}},
  blockConcurrencyWhile:(callback:()=>unknown)=>Promise.resolve(callback()),getWebSockets:()=>sockets};
 let machine:MachineDO;
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate],realMachineRouting:true,machineFetch:request=>machine.fetch(request)});
 machine=new MachineDO(ctx,{CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>f.project.fetch(request)})}} as any);
 let attachment:any={machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'managed-integration'};
 const socket={readyState:1,deserializeAttachment:()=>attachment,serializeAttachment:(next:any)=>{attachment=next;},
               send:(raw:string)=>frames.push(JSON.parse(raw))};sockets.push(socket);
 const headers={'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'machine:h1',kind:'machine',resource_id:'h1',
                generation:'1',scopes:['machine:heartbeat','machine:offer','session:report']})};
 const beat=await machine.fetch(new Request('https://machine.test/api/heartbeat',{method:'POST',headers,
  body:JSON.stringify({os:'linux',labels:[],engines:['claude'],capabilities:['headless','effort:claude','managed:hub-claude:opus:medium:v1']})}));
 assert.equal(beat.status,200);
 await machine.webSocketMessage(socket as any,JSON.stringify({type:'managed.claude.ready',protocol:'hub2-managed-claude-exec-v1',ready:true}));
 const own=await intake(f,'real-managed'),request={key:'real-managed',workspace:'/tmp/proof',engine:'claude',model:'opus',
  effort:'medium',managed_credential_label:'hub-claude'};
 const result=await f.call('/api/intakes/'+own.id+'/start','POST',request);assert.equal(result.status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const offered=frames.find(frame=>frame.type==='session.offer').offer;
 assert.equal(offered.request_digest,saga.request_digest);assert.equal(offered.launch.managed_credential_label,'hub-claude');
 assert.equal(offered.account_id,'claude');assert.equal(offered.operation_id,saga.attempt_operation_id);
 await machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:saga.session_id,epoch:saga.epoch}));
 assert.equal(frames.at(-1).type,'ack');
 assert.equal((f.sql.prepare('SELECT state FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).state,'admitted');
 assert.equal((database.prepare('SELECT state FROM sessions WHERE id=?').get(saga.session_id) as any).state,'claimed');
 f.sql.close();f.collectorSql.close();database.close();
});

test('unfinished managed Claude continuation keeps selector and refuses instead of using native credentials',async()=>{
 const candidate={id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate],machineCapabilities:['headless','effort:claude','managed:hub-claude:opus:medium:v1']});
 const own=await intake(f,'managed-continuation');
 const response=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'managed-continuation',workspace:'/tmp/proof',
  engine:'claude',model:'opus',effort:'medium',managed_credential_label:'hub-claude'});
 assert.equal(response.status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 f.sql.prepare("UPDATE dispatch_sagas SET state='admitted' WHERE operation_id=?").run(saga.operation_id);
 const binding={operation_id:saga.operation_id,attempt_operation_id:saga.attempt_operation_id,session_id:saga.session_id,
  machine_id:saga.machine_id,epoch:saga.epoch,native_id:'11111111-2222-4333-8444-555555555555'};
 assert.equal((await f.call('/_internal/started','POST',binding)).status,201);
 assert.equal((await f.call('/_internal/finish','POST',{...binding,exit_code:0,native_exit_confirmed:true,
  evidence:{result:'exit',native_deadline:{exceeded:false}}})).status,200);
 await f.project.alarm();
 const saved=f.sql.prepare('SELECT final_evidence_json FROM intakes WHERE id=?').get(own.id) as any;
 const completion=JSON.parse(saved.final_evidence_json).completion;
 assert.equal(completion.continuation.state,'refused');assert.equal(completion.continuation.last_reason,'forbidden');
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).n,1,
  'no new native-default continuation may be reserved');
 assert.equal(JSON.parse((f.sql.prepare('SELECT launch_spec_json FROM dispatch_sagas WHERE operation_id=?').get(saga.operation_id) as any).launch_spec_json).managed_credential_label,'hub-claude');
 f.sql.close();f.collectorSql.close();
});

test('same-intake history honors limit with exclusive after cursor and traverses >100 events losslessly',async()=>{
 const f=fixture(),own=await intake(f,'paged'),other=await intake(f,'paged-other'),project=f.project as any;
 project.transaction(()=>{for(let i=0;i<249;i++)project.appendEvent(own.id,'page-'+i,'human:admin','note',{note:'n'+i},Date.now());
 project.appendEvent(other.id,'other-1','human:admin','note',{note:'other'},Date.now());});
 const path='/api/intakes/'+own.id+'/history',seqs=(h:any)=>h.events.map((e:any)=>e.seq);
 const def=await body(await f.call(path));assert.equal(def.events.length,100);assert.equal(def.next,100);assert.deepEqual(seqs(def),Array.from({length:100},(_,i)=>i+1));
 const one=await body(await f.call(path+'?limit=1'));assert.deepEqual(seqs(one),[1]);assert.equal(one.next,1);
 const seven=await body(await f.call(path+'?limit=7&after=3'));assert.deepEqual(seqs(seven),[4,5,6,7,8,9,10]);assert.equal(seven.next,10);
 for(const limit of [1,7,100,undefined]){
  const seen:number[]=[];let after=0,guard=0;
  for(;;){const h=await body(await f.call(path+'?after='+after+(limit?'&limit='+limit:'')));assert(h.events.length<=(limit??100));seen.push(...seqs(h));if(h.next===null)break;assert.equal(h.next,seqs(h).at(-1));after=h.next;assert(++guard<400);}
  assert.deepEqual(seen,Array.from({length:250},(_,i)=>i+1),'limit '+limit);
 }
 const last=await body(await f.call(path+'?after=245&limit=5'));assert.deepEqual(seqs(last),[246,247,248,249,250]);assert.equal(last.next,null);
 const exact=await body(await f.call(path+'?after=240&limit=10'));assert.equal(exact.events.length,10);assert.equal(exact.next,null);
 const beyond=await body(await f.call(path+'?after=250&limit=5'));assert.deepEqual(beyond,{events:[],next:null});
 for(const bad of ['0','-1','101','1.5','abc','','Infinity','NaN','1e1','0x10',' 5','5%20','1;DROP TABLE intakes','%2B5','0005'.replace('0005','1000000')]){
  const r=await f.call(path+'?limit='+bad);assert.equal(r.status,400,'limit='+bad);assert.equal((await body(r)).error,'invalid_limit');
 }
 assert.equal((await f.call(path+'?limit=5&limit=500')).status,200);
 assert.equal((await f.call(path+'?after=-1&limit=5')).status,400);
 assert.equal((await f.call(path+'?after=abc')).status,400);
 assert.equal((await f.call('/api/intakes/'+other.id+'/history?limit=100')).status,200);
 assert.deepEqual(seqs(await body(await f.call('/api/intakes/'+other.id+'/history?limit=100'))),[1,2]);
 assert.equal((await f.call('/api/intakes/00000000-0000-4000-8000-000000000000/history?limit=5')).status,404);
 assert.equal((await f.call(path+'?limit=5','GET',undefined,{id:'human:nobody',kind:'operator',scopes:[]})).status,403);
 f.sql.close();f.collectorSql.close();
});

test('scoped worker session creates child intakes and starts child sessions while failing loudly on missing scopes',async()=>{
 const candidate={id:'codex-sol',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true};
 const f=fixture({modelCandidates:[candidate]}),parent=await intake(f,'orch-parent'),unrelated=await intake(f,'unrelated-task');
 const worker={id:'session:11111111-1111-4111-8111-111111111111',kind:'agent' as const,resource_id:parent.id,
  scopes:['intake:read','intake:append','intake:create','session:start','routing:read','worker_project:org/a']};
 const created=await f.call('/api/intakes?project=org/a','POST',{key:'worker-child-1',title:'Child task',text:'Do child work',acceptance_criteria:['Child done']},worker);
 assert.equal(created.status,201);
 const child=(await body(created)).intake;
 assert.equal(child.parent_intake_id,parent.id);
 assert.equal((await f.call('/api/intakes/'+child.id,'GET',undefined,worker)).status,200);
 assert.equal((await f.call('/api/intakes/'+unrelated.id,'GET',undefined,worker)).status,403);
 const started=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'start-child-1',workspace:'/tmp/child'},worker);
 assert.equal(started.status,201);
 const selfStart=await f.call('/api/intakes/'+parent.id+'/start','POST',{key:'start-self',workspace:'/tmp/self'},worker);
 assert.equal(selfStart.status,403);
 assert.equal((await body(selfStart)).missing_scope,'operator:admin');
 const unrelatedStart=await f.call('/api/intakes/'+unrelated.id+'/start','POST',{key:'start-unrelated',workspace:'/tmp/u'},worker);
 assert.equal(unrelatedStart.status,403);
 assert.equal((await body(unrelatedStart)).missing_scope,'session:start');
 const foreignCreate=await f.call('/api/intakes?project=org/b','POST',{key:'foreign-c',title:'X',text:'Y',acceptance_criteria:['Z']},worker);
 assert.equal(foreignCreate.status,403);
 assert.equal((await body(foreignCreate)).missing_scope,'intake:write');
 const noStart={id:'human:limited',kind:'operator' as const,scopes:['intake:read']};
 const deniedStart=await f.call('/api/intakes/'+child.id+'/start','POST',{key:'no-scope-start',workspace:'/tmp/n'},noStart);
 assert.equal(deniedStart.status,403);
 assert.equal((await body(deniedStart)).missing_scope,'session:start');
 f.sql.close();f.collectorSql.close();
});

test('shell interactive start is refused with a typed capability reason before any dispatch is consumed',async()=>{
 const f=fixture({schemaMode:'apply',machineCapabilities:['headless','modes:v1:shell:h']});
 try{
  const own=await intake(f,'shell-interactive');
  await f.control.fetch(new Request('https://c.test/api/shell-grants',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(admin)},body:JSON.stringify({actor_id:'human:alexey',machine_id:'h1'})}));
  const refused=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'shell-interactive-start',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},{id:'human:alexey',kind:'operator',scopes:['shell:start','project:org/a']});
  assert.equal(refused.status,409);
  assert.equal((await body(refused)).error,'launcher_capability_unavailable_interactive');
  assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).n,0);
 }finally{f.sql.close();f.collectorSql.close();}
});

test('interactive shell enforces capability, per-user/host grants, revocation, and scoped session ID binding',async()=>{
 const f=fixture({schemaMode:'apply',machineCapabilities:['headless','modes:v1:shell:hi']});
 let controlDown=false;
 const machineSql=new DatabaseSync(':memory:');
 const machineCtx:any={id:{toString:()=>'m/h1'},getWebSockets:()=>[],storage:{sql:{exec(q:string,...a:any[]){const p=machineSql.prepare(q);const rows=p.columns().length?p.all(...a):(p.run(...a),[]);return{toArray:()=>rows};}},transactionSync(fn:any){machineSql.exec('BEGIN');try{const r=fn();machineSql.exec('COMMIT');return r;}catch(e){machineSql.exec('ROLLBACK');throw e;}},async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){},async get(){return undefined;},async put(){},async delete(){}},blockConcurrencyWhile:(fn:any)=>Promise.resolve(fn())};
 const machine=new MachineDO(machineCtx,{HUB2_SCHEMA_MIGRATIONS:'apply',CONTROL:{idFromName:()=>'global',get:()=>({fetch:async(i:any,init?:any)=>{if(controlDown)throw new Error('control_down');const r=i instanceof Request?i:new Request(i,init);return new URL(r.url).pathname.startsWith('/_internal/shell-grants/')?f.control.fetch(r):Response.json({ok:true});}})},PROJECTS:{idFromName:()=>'org/a',get:()=>({fetch:async()=>Response.json({ok:true})})},MACHINES:{idFromName:()=>'h1',get:()=>machine},ACCOUNTS:{idFromName:()=>'a',get:()=>({fetch:async()=>Response.json({ok:true})})},MAILBOXES:{idFromName:()=>'m',get:()=>({fetch:async()=>Response.json({ok:true})})}} as any);
 try{
  const operator={id:'human:alexey',kind:'operator',scopes:['shell:start','project:org/a']};
  const agent={id:'session:other',kind:'agent',resource_id:'org/a',scopes:['operator:admin','session:start','shell:start','project:org/a']};
  const own=await intake(f,'shell-grant');
  assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'no-grant',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},operator)).status,403);
  assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'agent-deny',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},agent)).status,403);
  const granted=await f.control.fetch(new Request('https://c.test/api/shell-grants',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(admin)},body:JSON.stringify({actor_id:'human:alexey',machine_id:'h1'})}));
  assert.equal(granted.status,201);
  assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:'wrong-host',workspace:'relay',engine:'shell',machine_id:'h2',interactive:true},operator)).status,403);
  const started=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'granted-start',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},operator);
  assert.equal(started.status,201);
  const sid=(await body(started)).session.id;
  const reserve=await machine.fetch(new Request('https://m.test/_internal/reserve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:'op-1',dispatch_id:'d-1',session_id:sid,project_id:'org/a',intake_id:own.id,machine_id:'h1',request_digest:'a'.repeat(64),attempt:0,title:'shell',acceptance_criteria:['ok'],launch:{workspace:'/tmp',engine:'shell',model:'shell',prompt:'await',interactive:true,timeout_seconds:60,shell_actor_id:'human:alexey'}})}));
  assert.equal(reserve.status,201);
  machineSql.prepare("UPDATE sessions SET state='running',native_id='11111111-1111-4111-8111-111111111111' WHERE id=?").run(sid);
  const cmd=(p:string,a:any)=>machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(a)},body:JSON.stringify({kind:'send',text:'echo hi',key:p})}));
  assert.equal((await cmd('k-proj',{id:'human:alexey',kind:'operator',resource_id:'org/a',scopes:['session:send']})).status,403);
  assert.equal((await cmd('k-other',{id:'human:alexey',kind:'operator',resource_id:'other-sid',scopes:['session:send']})).status,403);
  assert.equal((await cmd('k-other-admin',{id:'human:alexey',kind:'operator',resource_id:'other-sid',scopes:['operator:admin']})).status,403);
  assert.equal((await cmd('k-agent',{id:'session:worker',kind:'agent',resource_id:sid,scopes:['operator:admin','session:send']})).status,403);
  assert.equal((await cmd('k-ok',{id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:send']})).status,201);
  // Common authenticated operator credential (ControlAuth.preparedIssue / verifyKnownCredential: scopes=['operator:admin'], resource_id=undefined) works for the owning granted principal.
  const commonAlexey={id:'human:alexey',kind:'operator',scopes:['operator:admin'],family_id:'fam-alexey',generation:'gen-alexey',client_id:'hub-cli'};
  assert.equal((await cmd('k-common-ok',commonAlexey)).status,201);
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid,{headers:{'x-hub2-actor':JSON.stringify(commonAlexey)}}))).status,200);
  // Missing shell_actor_id on an interactive shell session fails closed even for a granted operator.
  const sidNoOwner='99999999-9999-4999-8999-999999999999';
  assert.equal((await machine.fetch(new Request('https://m.test/_internal/reserve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:'op-no-owner',dispatch_id:'d-no-owner',session_id:sidNoOwner,project_id:'org/a',intake_id:own.id,machine_id:'h1',request_digest:'f'.repeat(64),attempt:0,title:'shell-no-owner',acceptance_criteria:['ok'],launch:{workspace:'/tmp',engine:'shell',model:'shell',prompt:'await',interactive:true,timeout_seconds:60}})}))).status,201);
  machineSql.prepare("UPDATE sessions SET state='running',native_id='88888888-8888-4888-8888-888888888888' WHERE id=?").run(sidNoOwner);
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sidNoOwner+'/commands',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(commonAlexey)},body:JSON.stringify({kind:'send',text:'echo no-owner',key:'k-no-owner'})}))).status,403);
  // 6. Wake endpoints also enforce operator-only, exact-session-ID / owner binding on shell sessions.
  const wake=(m:string,p:string,a:any)=>machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/'+p,{method:m,headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(a)},...(m==='POST'?{body:JSON.stringify({key:'w-'+p,at:'now',prompt:'echo hi'})}:{})}));
  assert.equal((await wake('POST','wake',{id:'human:alexey',kind:'operator',resource_id:'org/a',scopes:['session:send']})).status,404);
  assert.equal((await wake('POST','wake',{id:'session:worker',kind:'agent',resource_id:sid,scopes:['operator:admin','session:send']})).status,404);
  assert.equal((await wake('GET','wakes',{id:'human:alexey',kind:'operator',resource_id:'org/a',scopes:['session:read']})).status,404);
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid,{headers:{'x-hub2-actor':JSON.stringify({id:'human:alexey',kind:'operator',resource_id:'org/a',scopes:['session:read']})}}))).status,404);
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid,{headers:{'x-hub2-actor':JSON.stringify({id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:read']})}}))).status,200);
  // Common authenticated operator credential (scopes=['operator:admin'], resource_id=undefined) also starts interactive shell when granted.
  const ownCommon=await intake(f,'shell-common-op');
  assert.equal((await f.call('/api/intakes/'+ownCommon.id+'/start','POST',{key:'common-start',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},commonAlexey)).status,201);
  // Grant lookup failure fails closed (never allows) for a principal that otherwise holds the exact scope or common operator credential.
  controlDown=true;
  assert.equal((await cmd('k-ctl-down',{id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:send']})).status,403);
  assert.equal((await cmd('k-ctl-down-common',commonAlexey)).status,403);
  controlDown=false;
  // Admin has no interactive shell exception: no grant -> start and session access denied.
  const adminNoGrant={id:'human:root',kind:'operator',scopes:['operator:admin','shell:start','project:org/a']};
  const own3=await intake(f,'shell-admin-nogrant');
  assert.equal((await f.call('/api/intakes/'+own3.id+'/start','POST',{key:'admin-nogrant',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},adminNoGrant)).status,403);
  assert.equal((await f.call('/api/intakes/'+own3.id+'/start','POST',{key:'admin-nogrant-auto',workspace:'relay',engine:'shell',interactive:true},adminNoGrant)).status,403);
  assert.equal((await cmd('k-admin',{id:'human:root',kind:'operator',resource_id:sid,scopes:['operator:admin','session:send']})).status,403);
  assert.equal((await cmd('k-admin-bare',{id:'human:root',kind:'operator',scopes:['operator:admin']})).status,403);
  assert.equal((await cmd('k-nogrant-other',{id:'human:other',kind:'operator',resource_id:sid,scopes:['session:send']})).status,403);
  // Revocation applies to the running session on the very next request.
  assert.equal((await f.control.fetch(new Request('https://c.test/api/shell-grants',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(admin)},body:JSON.stringify({actor_id:'human:alexey',machine_id:'h1',revoke:true})}))).status,200);
  for(const [k,kind] of [['r-send','send'],['r-cap','capture'],['r-stop','stop']] as const){
    const r=await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:send','session:capture','session:stop','session:read']})},body:JSON.stringify({kind,...(kind==='send'?{text:'echo hi'}:{}),key:k})}));
    assert.equal(r.status,403,kind);
  }
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid,{headers:{'x-hub2-actor':JSON.stringify({id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:read']})}}))).status,404);
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{headers:{'x-hub2-actor':JSON.stringify({id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:read']})}}))).status,404);
  assert.equal((await wake('POST','wake',{id:'human:alexey',kind:'operator',resource_id:sid,scopes:['session:send','session:capture','session:stop','session:read']})).status,404);
  const own2=await intake(f,'shell-revoked');
  assert.equal((await f.call('/api/intakes/'+own2.id+'/start','POST',{key:'after-revoke',workspace:'relay',engine:'shell',machine_id:'h1',interactive:true},operator)).status,403);
  // Legacy headless shell start stays admin-only and is not affected by shell grants.
  const own4=await intake(f,'shell-headless');
  assert.equal((await f.call('/api/intakes/'+own4.id+'/start','POST',{key:'hl-op',workspace:'relay',engine:'shell',machine_id:'h1'},operator)).status,403);
 }finally{machineSql.close();f.sql.close();f.collectorSql.close();}
});

test('interactive shell revocation runs bounded stop-only cleanup and queued commands cannot outlive the grant',async()=>{
 let controlDown=false;
 let skipMachineRevokePush=false;
 const pushed:any[]=[];
 let socketAttachment:any={machine_id:'h1',actor_id:'machine:h1',generation:'gen-1',stop_only:false};
 const fakeSocket:any={
  readyState:1,
  deserializeAttachment:()=>socketAttachment,
  send:(raw:string)=>{pushed.push(JSON.parse(raw));},
  close:()=>{},
 };
 const machineSql=new DatabaseSync(':memory:');
 const machineCtx:any={
  id:{toString:()=>'m/h1'},
  getWebSockets:()=>[fakeSocket],
  storage:{
   sql:{exec(q:string,...a:any[]){const p=machineSql.prepare(q);const rows=p.columns().length?p.all(...a):(p.run(...a),[]);return{toArray:()=>rows};}},
   transactionSync(fn:any){machineSql.exec('BEGIN');try{const r=fn();machineSql.exec('COMMIT');return r;}catch(e){machineSql.exec('ROLLBACK');throw e;}},
   async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){},async get(){return undefined;},async put(){},async delete(){},
  },
  blockConcurrencyWhile:(fn:any)=>Promise.resolve(fn()),
 };
 const controlSql=new DatabaseSync(':memory:');
 const controlCtx:any={
  id:{toString:()=>'control/global'},
  storage:{
   sql:{exec(q:string,...a:any[]){const p=controlSql.prepare(q);const rows=p.columns().length?p.all(...a):(p.run(...a),[]);return{toArray:()=>rows};}},
   transactionSync(fn:any){controlSql.exec('BEGIN');try{const r=fn();controlSql.exec('COMMIT');return r;}catch(e){controlSql.exec('ROLLBACK');throw e;}},
   async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){},async get(){return undefined;},async put(){},async delete(){},
  },
  blockConcurrencyWhile:(fn:any)=>Promise.resolve(fn()),
 };
 let machine!:MachineDO;
 const control=new ControlDO(controlCtx,{
  HUB2_SCHEMA_MIGRATIONS:'apply',
  MACHINES:{idFromName:()=>'h1',get:()=>({fetch:async(i:any,init?:any)=>{
   if(skipMachineRevokePush)throw new Error('machine_push_skipped');
   const r=i instanceof Request?i:new Request(i,init);
   return machine.fetch(r);
  }})},
 } as any);
 machine=new MachineDO(machineCtx,{
  HUB2_SCHEMA_MIGRATIONS:'apply',
  CONTROL:{idFromName:()=>'global',get:()=>({fetch:async(i:any,init?:any)=>{
   const r=i instanceof Request?i:new Request(i,init);
   const p=new URL(r.url).pathname;
   if(p==='/_authorize')return Response.json({current:true});
   if(p.startsWith('/_internal/shell-grants/')){
    if(controlDown)throw new Error('control_down');
    return control.fetch(r);
   }
   return Response.json({ok:true});
  }})},
  PROJECTS:{idFromName:()=>'org/a',get:()=>({fetch:async()=>Response.json({ok:true})})},
  MACHINES:{idFromName:()=>'h1',get:()=>machine},
  ACCOUNTS:{idFromName:()=>'a',get:()=>({fetch:async()=>Response.json({ok:true})})},
  MAILBOXES:{idFromName:()=>'m',get:()=>({fetch:async()=>Response.json({ok:true})})},
 } as any);
 try{
  const grant=(actorId:string,revoke=false)=>control.fetch(new Request('https://c.test/api/shell-grants',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(admin)},
   body:JSON.stringify({actor_id:actorId,machine_id:'h1',...(revoke?{revoke:true}:{})}),
  }));
  // 1. Grant two principals on h1 and verify checkSessionCap allows shell:start without session:start/admin.
  assert.equal((await grant('human:alice')).status,201);
  assert.equal((await grant('human:bob')).status,201);
  const capRes=await control.fetch(new Request('https://c.test/_internal/session-cap/check',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:alice',kind:'operator',scopes:['shell:start']})},
   body:JSON.stringify({operation_id:'op-cap-1',session_id:'sid-cap-1'}),
  }));
  assert.equal(capRes.status,200);

  // 2. Reserve and start an interactive shell owned by human:alice.
  const sid='11111111-1111-4111-8111-111111111111';
  const reserve=await machine.fetch(new Request('https://m.test/_internal/reserve',{
   method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({operation_id:'op-sh1',dispatch_id:'d-sh1',session_id:sid,project_id:'org/a',intake_id:'in-1',machine_id:'h1',request_digest:'b'.repeat(64),attempt:0,title:'shell',acceptance_criteria:['ok'],launch:{workspace:'/tmp',engine:'shell',model:'shell',prompt:'await',interactive:true,timeout_seconds:60,shell_actor_id:'human:alice'}}),
  }));
  assert.equal(reserve.status,201);
  machineSql.prepare("UPDATE sessions SET state='running',native_id='22222222-2222-4222-8222-222222222222' WHERE id=?").run(sid);

  // Owner binding: bob has a grant on h1 but cannot access alice's shell session even with exact resource_id or common operator:admin credential.
  const bobCmd=await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:bob',kind:'operator',resource_id:sid,scopes:['session:send']})},
   body:JSON.stringify({kind:'send',text:'echo stolen',key:'bob-1'}),
  }));
  assert.equal(bobCmd.status,403);
  const bobAdminCmd=await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:bob',kind:'operator',scopes:['operator:admin']})},
   body:JSON.stringify({kind:'send',text:'echo stolen-admin',key:'bob-2'}),
  }));
  assert.equal(bobAdminCmd.status,403);

  // 3. Queue send + capture commands while grant is active, then revoke via ControlDO.
  pushed.length=0;
  const sendRes=await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:alice',kind:'operator',resource_id:sid,scopes:['session:send']})},
   body:JSON.stringify({kind:'send',text:'echo secret-cmd',key:'alice-send-1'}),
  }));
  assert.equal(sendRes.status,201);
  const sendId=(await body(sendRes)).command.id;
  const capCmdRes=await machine.fetch(new Request('https://m.test/api/sessions/'+sid+'/commands',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:alice',kind:'operator',resource_id:sid,scopes:['session:capture']})},
   body:JSON.stringify({kind:'capture',key:'alice-cap-1'}),
  }));
  assert.equal(capCmdRes.status,201);

  pushed.length=0;
  const revoked=await grant('human:alice',true);
  assert.equal(revoked.status,200);
  const revokeBody=await body(revoked);
  // Cleanup response is strictly bounded metadata: zero command text or capture output.
  assert.equal(revokeBody.revoked,true);
  assert.equal(revokeBody.cleanup.status,'dispatched');
  assert.equal(revokeBody.cleanup.stop_requested,1);
  assert.equal(revokeBody.cleanup.commands_cancelled,2);
  assert.equal(JSON.stringify(revokeBody).includes('secret-cmd'),false);

  // Queued send and capture were immediately failed with shell_grant_revoked; only stop was pushed.
  const rows=machineSql.prepare('SELECT kind,state,result_json FROM session_commands WHERE session_id=? ORDER BY created_at,id').all(sid) as any[];
  const byKind=Object.fromEntries(rows.map(r=>[r.kind,r]));
  assert.equal(byKind.send.state,'failed');
  assert.equal(JSON.parse(byKind.send.result_json).error,'shell_grant_revoked');
  assert.equal(byKind.capture.state,'failed');
  assert.equal(JSON.parse(byKind.capture.result_json).error,'shell_grant_revoked');
  assert.equal(byKind.stop.state,'pending');
  assert.equal(pushed.length,1);
  assert.equal(pushed[0].type,'session.command');
  assert.equal(pushed[0].command.kind,'stop');

  // Late host ack for the cancelled send command is rejected (409 command_not_pending).
  const lateAck=await machine.fetch(new Request(`https://m.test/api/sessions/${sid}/commands/${sendId}/ack`,{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report']})},
   body:JSON.stringify({epoch:1,result:{delivered:true}}),
  }));
  assert.equal(lateAck.status,409);

  // 4. Defense-in-depth: queued command cannot outlive revocation even if the revocation push to MachineDO was missed.
  assert.equal((await grant('human:alice',false)).status,201);
  const sid2='33333333-3333-4333-8333-333333333333';
  assert.equal((await machine.fetch(new Request('https://m.test/_internal/reserve',{
   method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({operation_id:'op-sh2',dispatch_id:'d-sh2',session_id:sid2,project_id:'org/a',intake_id:'in-2',machine_id:'h1',request_digest:'c'.repeat(64),attempt:0,title:'shell2',acceptance_criteria:['ok'],launch:{workspace:'/tmp',engine:'shell',model:'shell',prompt:'await',interactive:true,timeout_seconds:60,shell_actor_id:'human:alice'}}),
  }))).status,201);
  machineSql.prepare("UPDATE sessions SET state='running',native_id='44444444-4444-4444-8444-444444444444' WHERE id=?").run(sid2);
  // Mark sid1 stopped so only sid2 has pending commands.
  machineSql.prepare("UPDATE sessions SET state='stopped' WHERE id=?").run(sid);
  machineSql.prepare("UPDATE session_commands SET state='acked' WHERE session_id=? AND kind='stop'").run(sid);
  // Queue a send while host socket is detached (no sockets), then revoke with missed MachineDO push.
  const savedGetWs=machineCtx.getWebSockets;
  machineCtx.getWebSockets=()=>[];
  assert.equal((await machine.fetch(new Request('https://m.test/api/sessions/'+sid2+'/commands',{
   method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'human:alice',kind:'operator',resource_id:sid2,scopes:['session:send']})},
   body:JSON.stringify({kind:'send',text:'echo must-not-dispatch',key:'alice-queued-2'}),
  }))).status,201);
  skipMachineRevokePush=true;
  const rev2=await grant('human:alice',true);
  assert.equal(rev2.status,200);
  assert.equal((await body(rev2)).cleanup.status,'unavailable');
  skipMachineRevokePush=false;
  machineCtx.getWebSockets=savedGetWs;

  // Fail closed when CONTROL is down at dispatch time: queued send must NOT be pushed.
  controlDown=true;
  pushed.length=0;
  await (machine as any).notifyPendingCommands('h1');
  assert.equal(pushed.length,0);
  controlDown=false;

  // When CONTROL is reachable, dispatch re-checks grant, cancels the queued send, and pushes ONLY stop.
  await (machine as any).notifyPendingCommands('h1');
  assert.equal(pushed.length,1);
  assert.equal(pushed[0].command.kind,'stop');
  assert.equal(pushed[0].command.session_id,sid2);
  const send2=machineSql.prepare("SELECT state,result_json FROM session_commands WHERE session_id=? AND kind='send'").get(sid2) as any;
  assert.equal(send2.state,'failed');
  assert.equal(JSON.parse(send2.result_json).error,'shell_grant_revoked');

  // Stop-only safety socket delivers ONLY stop, never send/capture.
  socketAttachment={machine_id:'h1',actor_id:'machine:h1',generation:'gen-1',stop_only:true};
  pushed.length=0;
  await (machine as any).notifyPendingCommands('h1');
  assert.equal(pushed.length,1);
  assert.equal(pushed[0].command.kind,'stop');
 }finally{machineSql.close();controlSql.close();}
});

const guardModels=[
 {id:'opus-medium',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
 {id:'opus-high',engine:'claude',model:'opus',effort:'high',account_id:'claude',weight:1,capabilities:[],enabled:true},
];

test('deep tier and high or max effort starts need a reason; a default medium start is not',async()=>{
 const f=fixture({modelCandidates:guardModels});
 const own=await intake(f,'start-guard');
 const start=(key:string,extra:any)=>f.call('/api/intakes/'+own.id+'/start','POST',{key,workspace:'relay',machine_id:'h1',...extra});
 for(const [key,extra] of [['deep',{tier:'deep'}],['high',{effort:'high'}]] as const){
  const refused=await start('no-reason-'+key,extra);
  const refusal=await body(refused);
  assert.equal(refused.status,409,key+JSON.stringify(refusal));
  assert.equal(refusal.error,'start_reason_required');
  assert.match(JSON.stringify(refusal),/default is to fix the cause/);
 }
 assert.equal((f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any).n,0);
 const haiku=await start('medium-default',{model:'opus',effort:'medium'});
 assert.equal(haiku.status,201,JSON.stringify(await haiku.clone().json()));
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert.equal(JSON.parse(saga.launch_spec_json).start_reason,undefined);
});

test('deep tier start with a reason stores it on the launch spec',async()=>{
 const f=fixture({modelCandidates:guardModels});
 const own=await intake(f,'start-guard-reason');
 const started=await f.call('/api/intakes/'+own.id+'/start','POST',{key:'deep-reason',workspace:'relay',machine_id:'h1',tier:'deep',override_reason:'needs cross-repo design'});
 assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 assert.equal(JSON.parse(saga.launch_spec_json).start_reason,'needs cross-repo design');
});

async function runningShell(key:string,native:string){
 const database=new DatabaseSync(':memory:'),sockets:any[]=[];
 const context:any={storage:{sql:{exec(query:string,...args:any[]){const s=database.prepare(query);return{toArray:()=>s.columns().length?s.all(...args):(s.run(...args),[])};}},
  transactionSync(fn:()=>unknown){database.exec('BEGIN');try{const r=fn();database.exec('COMMIT');return r;}catch(e){database.exec('ROLLBACK');throw e;}},
  async getAlarm(){return null;},async setAlarm(){},async deleteAlarm(){}},blockConcurrencyWhile:(fn:()=>unknown)=>Promise.resolve(fn()),getWebSockets:()=>sockets};
 let machine:MachineDO;
 const f=fixture({machineFetch:r=>machine.fetch(r)});
 machine=new MachineDO(context,{CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,revoked:true})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(r:Request)=>f.project.fetch(r)})}} as any);
 const own=await intake(f,key);
 assert.equal((await f.call('/api/intakes/'+own.id+'/start','POST',{key:key+'-start',workspace:'relay',engine:'shell',machine_id:'h1'})).status,201);
 const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(own.id) as any;
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:key}),send:(_v:string)=>{}};
 sockets.push(socket);
 await machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:saga.session_id,epoch:saga.epoch}));
 const machineActor={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['session:report','machine:heartbeat']};
 assert.equal((await machine.fetch(new Request('https://machine.test/api/sessions/'+saga.session_id+'/started',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(machineActor)},
  body:JSON.stringify({operation_id:saga.attempt_operation_id,epoch:saga.epoch,native_id:native})}))).status,201);
 const call=(path:string,method='GET',value?:unknown)=>machine.fetch(new Request('https://machine.test'+path,{method,headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(admin)},...(value===undefined?{}:{body:JSON.stringify(value)})}));
 return{database,saga,call,stopPath:'/api/sessions/'+saga.session_id+'/commands'};
}

test('stopping a session with recent work needs a reason, stores it, and lists it in the 24h human-stop report',async()=>{
 const {database,saga,call,stopPath}=await runningShell('stop-guard','11111111-2222-4333-8444-666666666666');
 database.prepare('UPDATE native_sessions SET last_activity_at=? WHERE session_id=?').run(Date.now()-60_000,saga.session_id);
 const refused=await call(stopPath,'POST',{kind:'stop',key:'stop-no-reason'});
 const refusal=await body(refused);
 assert.equal(refused.status,409,JSON.stringify(refusal));
 assert.equal(refusal.error,'stop_reason_required');
 assert.match(JSON.stringify(refusal),/default is to fix the cause/);
 assert.equal((await call(stopPath,'POST',{kind:'stop',key:'stop-blank',reason:'   '})).status,409);
 assert.equal((await call(stopPath,'POST',{kind:'stop',key:'stop-long',reason:'x'.repeat(501)})).status,400);
 const stopped=await call(stopPath,'POST',{kind:'stop',key:'stop-reasoned',reason:'host is being drained'});
 assert.equal(stopped.status,201,JSON.stringify(await stopped.clone().json()));
 const shown=await body(await call('/api/sessions/'+saga.session_id));
 const view=shown.session??shown;
 assert.equal(view.stop_reason,'host is being drained');
 assert.equal(view.stop_of_healthy_session,true);
 const report=await body(await call('/api/sessions/human-stops'));
 assert.equal(report.items.length,1);
 assert.equal(report.items[0].stop_reason,'host is being drained');
});

test('stopping a stalled session needs no reason',async()=>{
 const {database,saga,call,stopPath}=await runningShell('stop-stalled','11111111-2222-4333-8444-777777777777');
 database.prepare('UPDATE native_sessions SET last_activity_at=? WHERE session_id=?').run(Date.now()-11*60_000,saga.session_id);
 const stopped=await call(stopPath,'POST',{kind:'stop',key:'stalled-stop'});
 assert.equal(stopped.status,201,JSON.stringify(await stopped.clone().json()));
});

test('compat POST and PATCH intake updates persist multiline acceptance criteria, enforce CAS and reject invalid/clear payloads',async()=>{
 const f=fixture(),initial=await intake(f,'ac-compat'),path='/api/intakes/'+initial.id;
 // Multiline string via compat POST persists ordered lines + note + CAS.
 const multi=await f.call(path,'POST',{key:'compat-multi',expected_version:initial.updated_at,acceptance_criteria:'AC1 first line\n- AC2 second line t11u\n3. AC3 third line t22u\n',note:'Multiline update'});
 assert.equal(multi.status,200,JSON.stringify(await multi.clone().json()));
 const multiBody=await body(multi);
 assert.deepEqual(multiBody.intake.acceptance_criteria,['AC1 first line','AC2 second line t11u','AC3 third line t22u']);
 const shownAfterMulti=await body(await f.call(path));
 assert.deepEqual(shownAfterMulti.intake.acceptance_criteria,['AC1 first line','AC2 second line t11u','AC3 third line t22u']);
 const histAfterMulti=await body(await f.call(path+'/history'));
 assert(histAfterMulti.events.some((e:any)=>e.kind==='intake_updated'&&e.body.note==='Multiline update'));

 // Array via compat POST and string via canonical PATCH both persist ordered lines.
 const arrResp=await f.call(path,'POST',{key:'compat-arr',expected_version:shownAfterMulti.intake.updated_at,acceptance_criteria:['Arr one','Arr two t33u']});
 assert.equal(arrResp.status,200);
 const shownAfterArr=await body(await f.call(path));
 assert.deepEqual(shownAfterArr.intake.acceptance_criteria,['Arr one','Arr two t33u']);
 const patchStr=await f.call(path,'PATCH',{key:'patch-str',expected_updated_at:shownAfterArr.intake.updated_at,acceptance_criteria:'Patch one\nPatch two t44u'});
 assert.equal(patchStr.status,200);
 const shownAfterPatch=await body(await f.call(path));
 assert.deepEqual(shownAfterPatch.intake.acceptance_criteria,['Patch one','Patch two t44u']);

 // Clearing, empty/whitespace, non-string/non-array, and invalid expected_version cannot return false-success.
 for (const [k,payload,expectedStatus] of [
  ['clear-null',{acceptance_criteria:null},400],
  ['empty-str',{acceptance_criteria:''},400],
  ['ws-str',{acceptance_criteria:'  \n  '},400],
  ['marker-only',{acceptance_criteria:'- \n2. '},400],
  ['empty-arr',{acceptance_criteria:[]},400],
  ['arr-empty-item',{acceptance_criteria:['ok','   ']},400],
  ['arr-non-str',{acceptance_criteria:['ok',123]},400],
  ['num-type',{acceptance_criteria:123},400],
  ['obj-type',{acceptance_criteria:{a:1}},400],
  ['bool-type',{acceptance_criteria:true},400],
  ['bad-version-str',{expected_version:'bad',acceptance_criteria:'Should fail'},400],
  ['bad-version-null',{expected_version:null,acceptance_criteria:'Should fail'},400],
  ['bad-note',{note:123,acceptance_criteria:'Should fail'},400],
  ['stale-version',{expected_version:shownAfterPatch.intake.updated_at-1,acceptance_criteria:'Stale'},409],
 ] as Array<[string,Record<string,unknown>,number]>) {
  const resp=await f.call(path,'POST',{key:'reject-'+k,...payload});
  assert.equal(resp.status,expectedStatus,'expected '+expectedStatus+' for '+k+', got '+resp.status);
 }
 const finalShown=await body(await f.call(path));
 assert.deepEqual(finalShown.intake.acceptance_criteria,['Patch one','Patch two t44u']);
});

test('intake 8146b538: a Hub recovery start repeating a confirmed exhausted route switches route; a pin is refused',async()=>{
 // The 09:59 CET continuation re-sent engine+model for Opus at 0% and drew the only candidate.
 const models=[...scopedModels,
  {id:'sol-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const f=fixture({modelCandidates:models,claudeQuota:0});
 const exhausted=[{policy_id:'opus-route',account_id:'claude',reason:'quota_exhausted'}];
 const refused=async(key:string,extra:Record<string,unknown>,actor:any=admin)=>{
  const response=await f.call('/api/intakes/'+(await intake(f,key)).id+'/start','POST',
   {key:'start-'+key,workspace:'/owned/scope',...extra},actor);
  assert.equal(response.status,503,key);
  const refusal=await body(response);
  assert.equal(refusal.error,'model_quota_exhausted',key);
  assert.deepEqual(JSON.parse(refusal.detail),{reason:'quota_exhausted',excluded:exhausted},key);
 };
 // An operator pin is never repicked, and neither is a pin a recovery start re-asserts.
 await refused('quota-pinned',{model:'opus',override_reason:'explicit opus'});
 await refused('quota-repinned',{engine:'claude',model:'opus',effort:'medium',model_pin:true,override_reason:'hub_completion_continuation'},
  {id:COMPLETION_ACTOR,kind:'agent',resource_id:'org/a',scopes:['session:start','intake:read','project:org/a']});
 for(const [actorId,reason] of [[COMPLETION_ACTOR,'hub_completion_continuation'],[RETRY_ACTOR,'hub_failed_intake_retry']] as const){
  const task=await intake(f,'quota-repeat-'+reason);
  const started=await f.call('/api/intakes/'+task.id+'/start','POST',{key:'repeat-'+reason,workspace:'/owned/scope',
   machine_id:'h1',engine:'claude',model:'opus',effort:'medium',override_reason:reason},
   {id:actorId,kind:'agent',resource_id:'org/a',scopes:['session:start','intake:read','project:org/a']});
  assert.equal(started.status,201,reason+': '+JSON.stringify(await started.clone().json()));
  const sessionId=(await body(started)).session.id;
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(task.id) as any;
  const launch=JSON.parse(saga.launch_spec_json),routing=JSON.parse(saga.routing_json);
  assert.deepEqual([launch.engine,launch.model,launch.effort],['codex','gpt-6.1-sol','medium'],'the recovery continues on a healthy route');
  assert.equal(routing.override_reason,null,'like the existing repick, the switched route is an automatic one');
  assert.equal(launch.start_reason,reason);assert.equal(routing.model_pin,undefined);
  assert.equal(routing.policy_id,'sol-route');
  const events=f.sql.prepare('SELECT kind,body_json FROM intake_events WHERE task_id=? ORDER BY seq').all(task.id) as any[];
  assert.equal(events.filter(row=>row.kind==='session_start_requested').length,1,'one start, not a retry pair');
  assert.deepEqual(events.filter(row=>row.kind==='model_route_quota_fallback').map(row=>JSON.parse(row.body_json)),
   [{session_id:sessionId,reason:'quota_exhausted',excluded:exhausted,next_policy_id:'sol-route',engine:'codex',model:'gpt-6.1-sol'}]);
 }
 // Stale/unknown quota is never exhaustion (see the picker tests): the repeat keeps a healthy quota route.
 const healthy=fixture({modelCandidates:models,claudeQuota:60});
 const task=await intake(healthy,'quota-healthy');
 const started=await healthy.call('/api/intakes/'+task.id+'/start','POST',{key:'repeat-healthy',workspace:'/owned/scope',
  machine_id:'h1',engine:'claude',model:'opus',effort:'medium',override_reason:'hub_completion_continuation'},
  {id:COMPLETION_ACTOR,kind:'agent',resource_id:'org/a',scopes:['session:start','intake:read','project:org/a']});
 assert.equal(started.status,201,JSON.stringify(await started.clone().json()));
 const saga=healthy.sql.prepare('SELECT launch_spec_json FROM dispatch_sagas WHERE intake_id=?').get(task.id) as any;
 assert.equal(JSON.parse(saga.launch_spec_json).model,'opus');
 const events=healthy.sql.prepare('SELECT kind FROM intake_events WHERE task_id=?').all(task.id) as any[];
 assert.ok(!events.some(row=>row.kind==='model_route_quota_fallback'));
});

test('intake 8146b538: a retried quota route switch replays its committed draw instead of a picker draw conflict',async()=>{
 // Recovery repeats Opus at 0% and switches to Sol; the switched draw is committed centrally before
 // the start persists. Capacity then refuses the start (429), or the Project fails after the capacity
 // reservation. The next attempt resends the same key, hence the same operation id and the same repeat draw.
 const models=[...scopedModels,
  {id:'sol-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const continuation={id:COMPLETION_ACTOR,kind:'agent',resource_id:'org/a',scopes:['session:start','intake:read','project:org/a']};
 for(const [name,options,firstStatus] of [['capacity',{denyCapacity:1},429],['lost-response',{lostCapResponse:true},500]] as const){
  const f=fixture({modelCandidates:models,claudeQuota:0,...options}),task=await intake(f,'quota-switch-'+name);
  const start={key:'switch-'+name,workspace:'/owned/scope',machine_id:'h1',engine:'claude',model:'opus',effort:'medium',
   override_reason:'hub_completion_continuation'};
  assert.equal((await f.call('/api/intakes/'+task.id+'/start','POST',start,continuation)).status,firstStatus,name);
  assert.equal(f.sql.prepare('SELECT COUNT(*) AS n FROM dispatch_sagas').get()!.n,0,name+': the start did not persist');
  // Only the lost response leaves the capacity reservation behind; a capacity refusal reserves nothing.
  const reserved=f.collectorSql.prepare('SELECT operation_id,session_id FROM session_start_reservations').get() as {operation_id:string;session_id:string}|undefined;
  assert.equal(reserved!==undefined,name==='lost-response',name+': reservation state after the failed start');
  const committedRows=()=>f.collectorSql.prepare('SELECT operation_id,attempt FROM picker_draws ORDER BY operation_id,attempt').all()
   .map((row:any)=>({operation_id:row.operation_id,attempt:row.attempt}));
  const committed=committedRows();
  assert.equal(committed.length,1,name+': the switched draw is already committed');
  const retried=await f.call('/api/intakes/'+task.id+'/start','POST',start,continuation);
  assert.equal(retried.status,201,name+': '+JSON.stringify(await retried.clone().json()));
  const saga=f.sql.prepare('SELECT * FROM dispatch_sagas WHERE intake_id=?').get(task.id) as any;
  assert.deepEqual(committed,[{operation_id:saga.operation_id+':quota-switch',attempt:0}],name+': under its own draw key');
  assert.deepEqual([saga.launch_spec_json,saga.routing_json].map(value=>JSON.parse(value).model),['gpt-6.1-sol','gpt-6.1-sol'],
   name+': the retry continues on the switched route');
  assert.equal(JSON.parse(saga.routing_json).model_pin,undefined);
  if(reserved)assert.deepEqual([saga.operation_id,saga.session_id],[reserved.operation_id,reserved.session_id],
   name+': the retried start reuses the reserved identities');
  assert.equal((await body(retried)).session.id,saga.session_id);
  assert.deepEqual(committedRows(),committed,
   name+': no second and no conflicting draw');
  assert.equal(f.collectorSql.prepare('SELECT total_picks FROM picker_alert_counters').get()!.total_picks,1,name+': the committed draw is replayed');
  const events=f.sql.prepare('SELECT kind FROM intake_events WHERE task_id=? ORDER BY seq').all(task.id) as any[];
  assert.deepEqual(events.map(row=>row.kind).filter(kind=>['session_start_requested','model_route_quota_fallback'].includes(kind)),
   ['session_start_requested','model_route_quota_fallback'],name+': one start and one recorded switch');
 }
});
