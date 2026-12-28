import { spawnSync } from 'node:child_process';
import { fstatSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { AccountDO } from '../src/account-do.ts';
import { NodeSqlStorage, NodeDurableStorage } from '../node/sqlite-storage.ts';
import { MachineDO } from '../src/machine-do.ts';
import { HOST_INVENTORY_LOST_MS, HOST_LAUNCH_QUEUE_MAX_MS, LIVE_SNAPSHOT_TTL_MS, CLAIMED_WITHOUT_NATIVE_GRACE_MS, isLiveActiveSession } from '../src/session-liveness.ts';

const machineActor={id:'machine:h1',kind:'machine',resource_id:'h1',generation:'1',scopes:['machine:heartbeat','session:report']};
const header={'Content-Type':'application/json','x-hub2-actor':JSON.stringify(machineActor)};

function fixture(revokeFailures=0,projectFailures=0,accounts?:unknown,missingResult=false){
 const database=new DatabaseSync(':memory:'),events:Array<{path:string;body:any}>=[],sockets:any[]=[];
 const revocations:any[]=[],kv=new Map<string,unknown>();let kvHook:((key:string)=>void)|undefined,kvDeleteHook:(()=>void)|undefined;
 let sqlHook:((query:string,args:unknown[])=>void)|undefined;
 let alarm:number|null=null;
 const ctx:any={id:{toString:()=> 'machine-h1'},storage:{sql:{exec(query:string,...args:unknown[]){
  sqlHook?.(query,args);
  const statement=database.prepare(query);let rows:unknown[]=[],rowsRead=0,rowsWritten=0;
  if(statement.columns().length){rows=statement.all(...args as any);rowsRead=rows.length;}
  else{const result=statement.run(...args as any);rowsWritten=Number(result.changes);}
  return{toArray:()=>rows,rowsRead,rowsWritten};
 }},async get(key:string){return structuredClone(kv.get(key));},async put(key:string,value:unknown){kv.set(key,structuredClone(value));kvHook?.(key);},async delete(key:string){kvDeleteHook?.();return kv.delete(key);},async getAlarm(){return alarm;},async setAlarm(value:number){alarm=value;},async deleteAlarm(){alarm=null;},transactionSync<T>(fn:()=>T):T{database.exec('BEGIN');try{const result=fn();database.exec('COMMIT');return result;}catch(error){database.exec('ROLLBACK');throw error;}}},
  blockConcurrencyWhile(fn:()=>unknown){return Promise.resolve(fn());},getWebSockets(){return sockets;}};
 const env:any={
  ACCOUNTS:accounts,
  CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{
   const request=input instanceof Request?input:new Request(input,init);
   if(new URL(request.url).pathname==='/_worker/revoke'){
    revocations.push(await request.json());
    if(revokeFailures>0){revokeFailures--;return Response.json({error:'unavailable'},{status:503});}
    return Response.json({revoked:true});
   }
   return Response.json({authorized:true});
  }})},
  MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:async(request:Request)=>{
   const path=new URL(request.url).pathname;
   if(path==='/_internal/reaped'&&projectFailures>0){projectFailures--;return Response.json({error:'unavailable'},{status:503});}
   events.push({path,body:await request.json()});return Response.json({ok:true,...(missingResult&&path==='/_internal/finish'?{missing_result:true}:{})});
  }})},
 };
 let machine=new MachineDO(ctx,env);
 const call=(path:string,method='GET',body?:unknown,headers:Record<string,string>={})=>machine.fetch(new Request('https://machine.test'+path,{method,headers:{...header,...headers},...(body===undefined?{}:{body:JSON.stringify(body)})}));
 return{database,kv,onSql:(fn:((query:string,args:unknown[])=>void)|undefined)=>{sqlHook=fn;},onKvDelete:(fn:(()=>void)|undefined)=>{kvDeleteHook=fn;},onKvPut:(fn:((key:string)=>void)|undefined)=>{kvHook=fn;},get machine(){return machine;},restart:()=>machine=new MachineDO(ctx,env),call,events,sockets,revocations,clearCache:()=>((machine as any).db.cache.clear()),get alarm(){return alarm;}};
}

async function startClaimed(f:ReturnType<typeof fixture>,sessionId:string,nativeId:string|null){
 const beat=await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]});assert.equal(beat.status,200);
 const reservation=await f.call('/_internal/reserve','POST',{operation_id:'op-'+sessionId,dispatch_id:'dispatch-'+sessionId,attempt:0,
  session_id:sessionId,project_id:'project-test',intake_id:'intake-'+sessionId,machine_id:'h1',request_digest:'digest-'+sessionId,
  title:'test session',acceptance_criteria:['test'],account_id:'codex',launch:{workspace:'/tmp',engine:'codex',model:'gpt-6.1-sol',prompt:'test work',interactive:false}});
 assert.equal(reservation.status,201);const reserved=await reservation.json() as any;
 assert.equal((await f.call('/_internal/activate','POST',{operation_id:'op-'+sessionId,session_id:sessionId,epoch:reserved.epoch})).status,201);
 f.database.prepare("UPDATE sessions SET state=?,native_id=?,updated_at=? WHERE id=?").run(nativeId?'running':'claimed',nativeId,Date.now(),sessionId);
 return reserved.epoch as number;
}

async function startOffered(f:ReturnType<typeof fixture>,sessionId:string,interactive=false){
 const beat=await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]});assert.equal(beat.status,200);
 const reservation=await f.call('/_internal/reserve','POST',{operation_id:'op-'+sessionId,dispatch_id:'dispatch-'+sessionId,attempt:0,
  session_id:sessionId,project_id:'project-test',intake_id:'intake-'+sessionId,machine_id:'h1',request_digest:'digest-'+sessionId,
  title:'test session',acceptance_criteria:['test'],account_id:'codex',launch:{workspace:'relay',engine:'codex',model:'gpt-6.1-sol',prompt:'test work',interactive,timeout_seconds:1800}});
 assert.equal(reservation.status,201);const reserved=await reservation.json() as any;
 assert.equal((await f.call('/_internal/activate','POST',{operation_id:'op-'+sessionId,session_id:sessionId,epoch:reserved.epoch})).status,201);
 return reserved.epoch as number;
}

async function positivelyReaped(){
 const f=fixture(),session='positive-reaped',native='11111111-2222-4333-8444-555555555555';
 const epoch=await startClaimed(f,session,native),now=Date.now();
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:session,native_id:native,phase:'exited',last_activity_at:now,exit_code:0,containment_empty:true,
 }]})).status,200);
 assert.equal((await f.call('/_internal/reap','POST',{dry_run:false})).status,200);
 const actor={'x-hub2-actor':JSON.stringify({id:'human:operator',kind:'operator',scopes:['operator:admin']})};
 const view=async()=>{const r=await f.call('/api/sessions/'+session,'GET',undefined,actor);assert.equal(r.status,200);return(await r.json() as any).session;};
 return{f,session,native,epoch,view,key:`reaped:op-${session}:${epoch}`};
}

test('stop proof lookup searches session history without scanning machine acknowledgements',async()=>{
 const f=fixture(),session='bounded-stop-proof',native='11111111-2222-4333-8444-555555555555';
 const epoch=await startClaimed(f,session,native),now=Date.now();
 f.database.prepare("UPDATE sessions SET state='stopped' WHERE id=?").run(session);f.clearCache();
 const insert=f.database.prepare(`INSERT INTO session_commands
  (id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at)
  VALUES(?,?,'h1',?,?,'digest','stop',NULL,'acked',?,?,?)`);
 const proof=JSON.stringify({stopped:true,evidence:'native_exit',native_id:native});
 for(let i=0;i<200;i++)insert.run('foreign-'+i,'other-session-'+i,epoch,'foreign-'+i,proof,now+i,now+i);
 insert.run('older',session,epoch,'older',proof,now-2,now-2);
 insert.run('latest',session,epoch,'latest',proof,now-1,now-1);
 insert.run('wrong-epoch',session,epoch+1,'wrong-epoch',JSON.stringify({stopped:true}),now+1,now+1);
 const queries:Array<{query:string;args:unknown[]}>=[];
 f.onSql((query,args)=>{if(query.includes('session_commands')&&query.includes('SELECT result_json'))queries.push({query,args});});
 const actor={'x-hub2-actor':JSON.stringify({id:'human:operator',kind:'operator',scopes:['operator:admin']})};
 const view=async()=>{const r=await f.call('/api/sessions/'+session,'GET',undefined,actor);assert.equal(r.status,200);return(await r.json() as any).session;};
 assert.equal((await view()).stop_confirmed,true);
 assert.equal(queries.length,1);
 const plan=f.database.prepare('EXPLAIN QUERY PLAN '+queries[0].query).all(...queries[0].args as any) as Array<{detail:string}>;
 assert.ok(plan.some(row=>row.detail.includes('SEARCH session_commands')&&row.detail.includes('(session_id=?)')),JSON.stringify(plan));
 assert.ok(!plan.some(row=>row.detail.includes('command_pending_machine')),JSON.stringify(plan));
 // A newer mismatched receipt must not expose an older valid acknowledgement.
 f.database.prepare('UPDATE session_commands SET result_json=? WHERE id=?').run(JSON.stringify({stopped:true,evidence:'native_exit',native_id:'foreign'}),'latest');f.clearCache();
 assert.notEqual((await view()).stop_confirmed,true);
});

test('a confirmed exit without finish stays visible after restart',async()=>{
 const {f,view}=await positivelyReaped();
 f.restart();
 assert.equal((await view()).attention.reason,'session_exited_without_finish');
});

test('positive reaped receipt confirms a stopped session without a stop ACK after restart',async()=>{
 const {f,session,view,key}=await positivelyReaped();
 assert.equal(f.database.prepare("SELECT COUNT(*) AS n FROM session_commands WHERE kind='stop'").get()!.n,0);
 assert.equal((f.database.prepare('SELECT state FROM machine_outbox WHERE id=?').get(key) as any).state,'delivered');
 // The proof must outlive the rolling native census. Absence is not the proof.
 f.database.exec('DELETE FROM native_sessions');f.restart();
 const actual=await view();assert.equal(actual.state,'stopped');assert.equal(actual.stop_confirmed,true);assert.equal(actual.evidence,null);
 assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,1);
 assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)!.state,'stopped');
});

test('positive reaped receipt permits only qualified late finish and keeps the stopped outcome',async()=>{
 const {f,session,native,epoch,view}=await positivelyReaped();
 const created=(f.database.prepare('SELECT created_at FROM sessions WHERE id=?').get(session) as any).created_at;
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,created);
 f.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$.timeout_seconds',1800) WHERE id=?").run(session);f.clearCache();
 const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence:{
  source:'aplexer_retirement',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
  native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:created+1800_000,exceeded:false}}};
 for(const evidence of [{...finish.evidence,containment_empty:false},
  {...finish.evidence,native_identity:{...finish.evidence.native_identity,workspace:'/foreign'}}]){
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...finish,evidence})).status,409);
  assert.equal((await view()).evidence,null);
 }
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 const actual=await view();assert.equal(actual.state,'stopped');assert.equal(actual.evidence.native_exit_confirmed,true);
 assert.equal(f.events.filter(e=>e.path==='/_internal/stopped-finish').length,1);
 assert.equal(f.events.filter(e=>e.path==='/_internal/finish').length,0);
});

test('positive reaped receipt fences reject mismatched identity, loss, sparse ACKs and active sessions',async()=>{
 const {f,session,epoch,view,key}=await positivelyReaped();
 const original=f.database.prepare('SELECT * FROM machine_outbox WHERE id=?').get(key) as any;
 const proof=JSON.parse(original.payload_json);
 for(const patch of [{session_id:'foreign'},{machine_id:'other-host'},{intake_id:'other-intake'},
  {native_id:'other-native'},{operation_id:'other-dispatch'},{attempt_operation_id:'other-attempt'},
  {epoch:epoch+1},{stopped:false},{reaped:false},{reason:'native_inventory_absent'},
  {observed_at:0},{observed_at:Date.now()+60000}]){
  f.database.prepare('UPDATE machine_outbox SET payload_json=? WHERE id=?').run(JSON.stringify({...proof,...patch}),key);f.clearCache();
  assert.notEqual((await view()).stop_confirmed,true,JSON.stringify(patch));
 }
 f.database.prepare('UPDATE machine_outbox SET payload_json=? WHERE id=?').run(original.payload_json,key);
 for(const [field,value] of [['state','pending'],['kind','lost'],['operation_id','other-op'],['project_id','other-project'],['created_at',0]] as const){
  f.database.prepare(`UPDATE machine_outbox SET ${field}=? WHERE id=?`).run(value,key);f.clearCache();
  assert.notEqual((await view()).stop_confirmed,true,field);
  f.database.prepare(`UPDATE machine_outbox SET ${field}=? WHERE id=?`).run(original[field],key);
 }
 f.database.prepare("UPDATE sessions SET state='running' WHERE id=?").run(session);f.clearCache();
 assert.notEqual((await view()).stop_confirmed,true);
 assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)!.state,'running');
 f.database.prepare("UPDATE sessions SET state='stopped' WHERE id=?").run(session);
 f.database.prepare('DELETE FROM machine_outbox WHERE id=?').run(key);
 f.database.prepare("INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at) VALUES('sparse',?,'h1',?,'sparse','digest','stop',NULL,'acked',?, ?, ?)")
  .run(session,epoch,JSON.stringify({stopped:true}),Date.now(),Date.now());f.clearCache();
 assert.notEqual((await view()).stop_confirmed,true,'state and a sparse legacy ACK cannot replace the missing positive receipt');
});

test('offer ACK loss can recover the delivered claim and binding only on its own host',async()=>{
 const f=fixture(),session='lost-claim-ack',epoch=await startOffered(f,session);
 const actor=(machine:string,scope:string)=>({'x-hub2-actor':JSON.stringify({
  id:'machine:'+machine,kind:'machine',resource_id:machine,scopes:[scope],
 })});
 const path='/api/sessions/'+session+'?claim_status=1';
 const status=async()=>{
  const response=await f.call(path,'GET',undefined,actor('h1','machine:offer'));
  assert.equal(response.status,200);
  return (await response.json() as any).session;
 };
 assert.equal((await status()).claim_confirmed,false);
 assert.equal((await f.call(path,'GET',undefined,actor('h2','machine:offer'))).status,404);
 assert.equal((await f.call(path,'GET',undefined,actor('h1','machine:heartbeat'))).status,404);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',
  generation:'1',connected_at:1,connection_id:'lost-claim-ack'}),send:(value:string)=>{
   if(JSON.parse(value).type==='ack')throw Error('connection lost');
  }};
 f.sockets.push(socket);
 const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
 assert.deepEqual(await status(),{id:session,operation_id:'op-'+session,epoch,state:'claimed',native_id:null,
  claim_confirmed:true,workspace_binding:binding});
 f.database.prepare("UPDATE machine_outbox SET state='pending' WHERE id=?").run('claim:op-'+session);
 f.clearCache();
 assert.equal((await status()).claim_confirmed,false);
});

test('session attention preserves stored deadline and native exit reasons',async()=>{
 const f=fixture(),session='finish-attention',native='11111111-2222-4333-8444-555555555555';
 await startClaimed(f,session,native);
 const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
 for (const reason of ['native_deadline_exceeded','native_exit_-1','native_exit_1','host_operation_failed']) {
  f.database.prepare('INSERT OR REPLACE INTO attention(session_id,reason,observed_at) VALUES(?,?,?)').run(session,reason,Date.now());
  f.clearCache();
  const detail=await (await f.call('/api/sessions/'+session,'GET',undefined,actor)).json() as any;
  const events=await (await f.call('/api/sessions/'+session+'/events','GET',undefined,actor)).json() as any;
  assert.equal(detail.session.attention.reason,reason);
  assert.equal(events.events.find((event:any)=>event.kind==='attention')?.reason,reason);
 }
});

test('session attention preserves launch-failure, outbox and SIGHUP exit reasons',async()=>{
 const f=fixture(),session='finish-attention-extra',native='11111111-2222-4333-8444-555555555555';
 await startClaimed(f,session,native);
 const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
 for (const [stored,expected] of [['launch_failed','launch_failed'],['outbox_retries_exhausted','outbox_retries_exhausted'],
   ['native_exit_129','native_exit_129'],['opaque_secret','host_operation_failed']] as Array<[string,string]>) {
  f.database.prepare('INSERT OR REPLACE INTO attention(session_id,reason,observed_at) VALUES(?,?,?)').run(session,stored,Date.now());
  f.clearCache();
  const detail=await (await f.call('/api/sessions/'+session,'GET',undefined,actor)).json() as any;
  const events=await (await f.call('/api/sessions/'+session+'/events','GET',undefined,actor)).json() as any;
  assert.equal(detail.session.attention.reason,expected,stored);
  assert.equal(events.events.find((event:any)=>event.kind==='attention')?.reason,expected,stored+' events');
 }
});

test('repo label ACK binds canonical cwd for public view and qualified exit without changing request',async()=>{
 const f=fixture(0,0,undefined,true),session='repo-label-lifecycle',epoch=await startOffered(f,session),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'repo-label'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
 const native='11111111-2222-4333-8444-555555555555';
 assert.equal((await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:native})).status,201);
 const admission=f.database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get('op-'+session) as any;
 const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
 const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence:{
  source:'aplexer_status',native_identity:{id:native,tag:'task-hub2-'+session,workspace:binding.resolved_workspace},
  containment_empty:true,native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:admission.observed_at+1800_000,exceeded:false}}};
 for(const bad of [
  {...finish,epoch:epoch+1},
  {...finish,native_id:'99999999-2222-4333-8444-555555555555'},
  {...finish,evidence:{...finish.evidence,native_identity:{...finish.evidence.native_identity,tag:'foreign'}}},
  {...finish,evidence:{...finish.evidence,native_identity:{...finish.evidence.native_identity,workspace:'/foreign/relay'}}},
 ])assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',bad)).status,409);
 const result=await f.call('/api/sessions/'+session+'/finish','POST',finish);
 assert.equal(result.status,201,JSON.stringify(await result.json()));
 assert.equal(launch.workspace,'relay');
 assert.equal((f.database.prepare('SELECT request_digest FROM sessions WHERE id=?').get(session) as any).request_digest,'digest-'+session);
 const view=await (await f.call('/api/sessions/'+session,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})})).json() as any;
 assert.equal(view.session.state,'failed');
 assert.equal(view.session.attention.reason,'session_missing_result');
 assert.equal(view.session.workspace,binding.resolved_workspace);
 assert.equal(view.session.requested_workspace,'relay');
 assert.equal(f.events.find(event=>event.path==='/_internal/claim')?.body.workspace_binding.resolved_workspace,binding.resolved_workspace);
 assert.equal(f.events.find(event=>event.path==='/_internal/finish')?.body.workspace_binding.resolved_workspace,binding.resolved_workspace);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 const retained=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'missing-result-capture'},{'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})});
 assert.equal(retained.status,201,'exit-0 missing_result session remains eligible for retained output capture');
});

test('workspace ACK replay pins once, omission never clears, and wrong absolute/epoch cannot bind',async()=>{
 for(const resolved of ['/owned/enrolled/relay','C:\\Work\\relay']){
  const f=fixture(),session='binding-replay',epoch=await startOffered(f,session),frames:any[]=[];
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'binding-replay'}),send:(value:string)=>frames.push(JSON.parse(value))};
  f.sockets.push(socket);
  const ack={type:'offer_ack',session_id:session,epoch,workspace_binding:{version:1,requested_workspace:'relay',resolved_workspace:resolved}};
  await f.machine.webSocketMessage(socket as any,JSON.stringify({...ack,epoch:epoch+1}));
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'offered');
  await f.machine.webSocketMessage(socket as any,JSON.stringify(ack));
  await f.machine.webSocketMessage(socket as any,JSON.stringify(ack));
  await f.machine.webSocketMessage(socket as any,JSON.stringify({...ack,workspace_binding:undefined}));
  const prior=f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any;
  await f.machine.webSocketMessage(socket as any,JSON.stringify({...ack,workspace_binding:{...ack.workspace_binding,resolved_workspace:'/foreign/relay'}}));
  assert.equal(frames.at(-1).error,'workspace_binding_conflict');
  assert.equal((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json,prior.launch_json);
  const offers=await (await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})})).json() as any;
  assert.equal(offers.offers[0].launch.workspace,'relay');
  assert.equal(offers.offers[0].launch._hub_workspace_binding,undefined);
 }
 const f=fixture(),session='absolute-binding',epoch=await startClaimed(f,session,null),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'absolute'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const prior=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,
  workspace_binding:{version:1,requested_workspace:'/tmp',resolved_workspace:'/foreign/tmp'}}));
 assert.equal(frames.at(-1).error,'invalid_workspace_binding');
 assert.deepEqual(f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session),prior);
});

test('legacy host label stays unbound and claimed binding upgrade uses a durable distinct receipt',async()=>{
 const f=fixture(),session='legacy-label-upgrade',epoch=await startOffered(f,session),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'upgrade'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const ack={type:'offer_ack',session_id:session,epoch};
 await f.machine.webSocketMessage(socket as any,JSON.stringify(ack));
 const original=f.database.prepare('SELECT payload_json FROM machine_outbox WHERE id=?').get('claim:op-'+session) as any;
 assert.equal(JSON.parse(original.payload_json).workspace_binding,undefined);
 const workspace='/'+'\u754c'.repeat(1023);
 const receipt=legacyUnobserved(session,epoch);receipt.evidence.workspace=workspace;
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,409);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({...ack,workspace_binding:{version:1,requested_workspace:'relay',resolved_workspace:workspace}}));
 assert.equal((f.database.prepare('SELECT payload_json FROM machine_outbox WHERE id=?').get('claim:op-'+session) as any).payload_json,original.payload_json);
 assert(f.database.prepare('SELECT id FROM machine_outbox WHERE id=?').get('workspace-claim:op-'+session));
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,evidence:{...receipt.evidence,workspace:workspace+'x'}})).status,409);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 assert.equal(f.events.find(event=>event.path==='/_internal/reaped')?.body.workspace_binding.resolved_workspace,workspace);
 const old=fixture(),oldSession='unbound-absolute-unicode',oldEpoch=await startClaimed(old,oldSession,null);
 old.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$.workspace',?) WHERE id=?").run(workspace,oldSession);
 old.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+oldSession,oldSession,oldEpoch,Date.now());
 old.clearCache();
 const unbound=legacyUnobserved(oldSession,oldEpoch);unbound.evidence.workspace=workspace;
 assert.equal((await old.call('/api/sessions/'+oldSession+'/finish','POST',unbound)).status,409);
});

test('actual Python Unicode ACK frames fit the existing Machine UTF16 frame and carry all path bytes',async()=>{
 const {spawnSync}=await import('node:child_process'),{fileURLToPath}=await import('node:url');
 for(const workspace of ['/'+'\u754c'.repeat(1023),'C:\\'+'\u{1f642}'.repeat(510)]){
  const f=fixture(),session='unicode-frame',epoch=await startOffered(f,session),frames:any[]=[];
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'unicode'}),send:(value:string)=>frames.push(JSON.parse(value))};
  f.sockets.push(socket);
  const binding={version:1,requested_workspace:'relay',resolved_workspace:workspace};
  const child=spawnSync('python3',['-I','-c',
   'import sys,json;sys.path.insert(0,sys.argv[1]);from agent_hub_host.agent import offer_ack_frame;print(offer_ack_frame(sys.argv[2],int(sys.argv[3]),json.loads(sys.argv[4])))',
   fileURLToPath(new URL('../host',import.meta.url)),session,String(epoch),JSON.stringify(binding)],{encoding:'utf8',timeout:120_000});
  assert.equal(child.status,0,child.stderr);
  const frame=child.stdout.trim();assert(frame.length<8192);assert(Buffer.byteLength(frame,'utf8')<8192);
  await f.machine.webSocketMessage(socket as any,frame);
  assert.equal(frames.at(-1).type,'ack');
  const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
  assert.deepEqual(launch._hub_workspace_binding,binding);
 }
});

test('running legacy label recovery stays reachable across ACK loss and accepts the same frozen exit',async()=>{
 const f=fixture(),session='legacy-running-upgrade',epoch=await startOffered(f,session),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'legacy-running'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const ack={type:'offer_ack',session_id:session,epoch};
 await f.machine.webSocketMessage(socket as any,JSON.stringify(ack));
 const native='11111111-2222-4333-8444-555555555555';
 assert.equal((await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:native})).status,201);
 const admitted=f.database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get('op-'+session) as any;
 const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence:{source:'aplexer_status',
  native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/owned/relay'},containment_empty:true,
  native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:admitted.observed_at+1800_000,exceeded:false}}};
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,409);
 const offers=async()=>((await (await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})})).json()) as any).offers;
 const recovery=(await offers())[0];
 assert.equal(recovery.claimed,true);assert.equal(recovery.recovery_native_id,native);
 assert.equal(recovery.launch.workspace,'relay');assert.equal(recovery.operation_id,'op-'+session);
 const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/relay'};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({...ack,workspace_binding:binding}));
 assert.deepEqual(frames.at(-1).workspace_binding,binding,'echo follows the durable binding transaction');
 const pinned=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session) as any;
 assert.equal(pinned.state,'running');assert.equal(pinned.native_id,native);assert.equal(pinned.epoch,epoch);
 assert.equal(JSON.parse(pinned.launch_json)._hub_workspace_repair_pending,true);
 // Simulate ACK loss/host crash before the local atomic requeue: the same
 // existing recovery wire remains available even though binding is now pinned.
 assert.equal((await offers())[0].recovery_native_id,native);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'resync'}));
 const frame=frames.filter(item=>item.type==='session.offer').at(-1);
 assert.equal(frame.offer.recovery_native_id,native);
 assert.equal(frame.offer.launch._hub_workspace_repair_pending,undefined);
 assert.equal(frame.offer.launch._hub_workspace_binding,undefined);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,201);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 assert.equal((await offers()).length,0);
 assert.equal(JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json)._hub_workspace_repair_pending,undefined);
});

test('historical label offers fill only spare capacity behind normal starts and exclude absolute paths',async()=>{
 const f=fixture();
 for(let i=0;i<12;i++){
  const session='historical-'+i;
  await startOffered(f,session);
  f.database.prepare("UPDATE sessions SET state='running',native_id=?,created_at=? WHERE id=?")
   .run('11111111-2222-4333-8444-'+String(i).padStart(12,'0'),i+1,session);
 }
 await startClaimed(f,'absolute-running','aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee');
 await startOffered(f,'fresh-one');await startOffered(f,'fresh-two');
 const response=await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})});
 const offers=(await response.json() as any).offers;
 assert.equal(offers.length,10);
 assert.deepEqual(offers.slice(0,2).map((offer:any)=>offer.session_id),['fresh-one','fresh-two']);
 assert(offers.slice(2).every((offer:any)=>offer.recovery_native_id&&offer.claimed===true));
 assert.equal(offers.some((offer:any)=>offer.session_id==='absolute-running'),false);
});

test('historical recovery rotates beyond ten pending rows and preserves progress across restart',async()=>{
 const f=fixture(),seen=new Set<string>(),frames:any[]=[];
 for(let i=0;i<21;i++){
  const session='rotation-'+String(i).padStart(2,'0');await startOffered(f,session);
  f.database.prepare("UPDATE sessions SET state='running',native_id=?,created_at=? WHERE id=?")
   .run('11111111-2222-4333-8444-'+String(i).padStart(12,'0'),i+1,session);
 }
 await startOffered(f,'fresh-rotation');
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'rotation'}),send:(value:string)=>frames.push(JSON.parse(value))};f.sockets.push(socket);
 const before=f.database.prepare('SELECT id,state,native_id,epoch,created_at,updated_at,request_digest FROM sessions ORDER BY id').all();
 for(let wave=0;wave<3;wave++){
  if(wave===1)f.restart();
  const response=await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})});
  const offers=(await response.json() as any).offers;
  assert.equal(offers.length,10);assert.equal(offers[0].session_id,'fresh-rotation');
  for(const offer of offers.slice(1)){
   seen.add(offer.session_id);
   assert.equal(offer.launch._hub_workspace_recovery_turn,undefined);
   await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:offer.session_id,epoch:offer.epoch,
    workspace_binding:{version:1,requested_workspace:'relay',resolved_workspace:'/owned/relay'}}));
  }
 }
 assert.equal(seen.size,21,'older live or unrecoverable pending rows must not starve an exited/deadletter row');
 assert.deepEqual(f.database.prepare('SELECT id,state,native_id,epoch,created_at,updated_at,request_digest FROM sessions ORDER BY id').all(),before);
});

test('recovery rotation normalizes malformed and exhausted turns without changing registry fields',async()=>{
 for(const exhausted of [false,true]){
  const f=fixture(),seen=new Set<string>();
  const invalid:any[]=['bad',-1,1.5,{},Number.MAX_SAFE_INTEGER+1];
  for(let i=0;i<11;i++){
   const session='counter-'+String(i).padStart(2,'0');await startOffered(f,session);
   const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
   launch._hub_workspace_recovery_turn=exhausted?Number.MAX_SAFE_INTEGER:invalid[i%invalid.length];
   f.database.prepare("UPDATE sessions SET state='running',native_id=?,created_at=?,launch_json=? WHERE id=?")
    .run('11111111-2222-4333-8444-'+String(i).padStart(12,'0'),i+1,JSON.stringify(launch),session);
  }
  await startOffered(f,'fresh-counter');
  const before=f.database.prepare('SELECT id,state,native_id,epoch,created_at,updated_at,request_digest FROM sessions ORDER BY id').all();
  for(let wave=0;wave<2;wave++){
   const offers=(await (await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})})).json() as any).offers;
   assert.equal(offers[0].session_id,'fresh-counter');assert.equal(offers.length,10);
   offers.slice(1).forEach((offer:any)=>seen.add(offer.session_id));
   if(wave===0)f.restart();
  }
  assert.equal(seen.size,11);
  for(const row of f.database.prepare("SELECT launch_json FROM sessions WHERE state='running'").all() as any[]){
   const turn=JSON.parse(row.launch_json)._hub_workspace_recovery_turn;
   assert(Number.isSafeInteger(turn)&&turn>=0&&turn<1000);
  }
  assert.deepEqual(f.database.prepare('SELECT id,state,native_id,epoch,created_at,updated_at,request_digest FROM sessions ORDER BY id').all(),before);
 }
});

test('rotation checkpoint failure is visible and never blocks normal offers; later retry advances',async()=>{
 const f=fixture(),seen=new Set<string>(),warnings:string[]=[];
 for(let i=0;i<11;i++){
  const session='checkpoint-'+String(i).padStart(2,'0');await startOffered(f,session);
  f.database.prepare("UPDATE sessions SET state='running',native_id=?,created_at=? WHERE id=?")
   .run('11111111-2222-4333-8444-'+String(i).padStart(12,'0'),i+1,session);
 }
 await startOffered(f,'fresh-checkpoint');
 f.database.exec("CREATE TRIGGER fail_rotation BEFORE UPDATE OF launch_json ON sessions BEGIN SELECT RAISE(ABORT,'synthetic checkpoint failure'); END");
 const warn=console.warn;console.warn=(message:any)=>warnings.push(String(message));
 try{
  const offers=(await (await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})})).json() as any).offers;
  assert.equal(offers[0].session_id,'fresh-checkpoint');assert.equal(offers.length,10);
 }finally{console.warn=warn;}
 assert.deepEqual(warnings,['[hub2] workspace recovery rotation checkpoint unavailable']);
 for(const row of f.database.prepare("SELECT launch_json FROM sessions WHERE state='running'").all() as any[])
  assert.equal(JSON.parse(row.launch_json)._hub_workspace_recovery_turn,undefined);
 f.database.exec('DROP TRIGGER fail_rotation');
 for(let wave=0;wave<2;wave++){
  const offers=(await (await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})})).json() as any).offers;
  assert.equal(offers[0].session_id,'fresh-checkpoint');
  offers.slice(1).forEach((offer:any)=>seen.add(offer.session_id));
 }
 assert.equal(seen.size,11);
});

test('malformed or overlong workspace ACK and oversized real frame never claim the offer',async()=>{
 const f=fixture(),session='binding-invalid',epoch=await startOffered(f,session),frames:any[]=[],closed:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'invalid'}),send:(value:string)=>frames.push(JSON.parse(value)),close:(...args:any[])=>closed.push(args)};
 f.sockets.push(socket);
 for(const binding of [
  {version:1,requested_workspace:'foreign',resolved_workspace:'/owned/relay'},
  {version:1,requested_workspace:'relay',resolved_workspace:'relative'},
  {version:1,requested_workspace:'relay',resolved_workspace:'/'+'x'.repeat(1024)},
  {version:1,requested_workspace:'relay',resolved_workspace:'/owned/relay',untrusted:true},
 ]){
  await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
  assert.equal(frames.at(-1).error,'invalid_workspace_binding');
 }
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,padding:'x'.repeat(8192)}));
 assert.equal(closed.at(-1)[0],1009);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'offered');
 assert.equal(f.database.prepare('SELECT * FROM launch_admissions').all().length,0);
 const injected=await f.call('/_internal/reserve','POST',{operation_id:'inject-op',dispatch_id:'inject-dispatch',attempt:0,
  session_id:'inject-session',project_id:'project-test',intake_id:'inject-intake',machine_id:'h1',request_digest:'inject-digest',
  title:'injected metadata',acceptance_criteria:['must refuse'],launch:{workspace:'relay',engine:'shell',model:'shell',prompt:'synthetic',interactive:false,
   _hub_workspace_binding:{version:1,requested_workspace:'relay',resolved_workspace:'/foreign'}}});
 assert.equal(injected.status,400);assert.equal((await injected.json() as any).error,'reserved_launch_field');
 assert.equal(f.database.prepare('SELECT id FROM sessions WHERE id=?').get('inject-session'),undefined);
 const reservedFlag=await f.call('/_internal/reserve','POST',{operation_id:'inject-op',dispatch_id:'inject-dispatch',attempt:0,
  session_id:'inject-session',project_id:'project-test',intake_id:'inject-intake',machine_id:'h1',request_digest:'inject-digest',
  title:'injected repair',acceptance_criteria:['must refuse'],launch:{workspace:'relay',engine:'shell',model:'shell',prompt:'synthetic',interactive:false,
   _hub_workspace_repair_pending:true}});
 assert.equal(reservedFlag.status,400);assert.equal((await reservedFlag.json() as any).error,'reserved_launch_field');
 const reservedTurn=await f.call('/_internal/reserve','POST',{operation_id:'inject-op',dispatch_id:'inject-dispatch',attempt:0,
  session_id:'inject-session',project_id:'project-test',intake_id:'inject-intake',machine_id:'h1',request_digest:'inject-digest',
  title:'injected turn',acceptance_criteria:['must refuse'],launch:{workspace:'relay',engine:'shell',model:'shell',prompt:'synthetic',interactive:false,
   _hub_workspace_recovery_turn:'malformed'}});
 assert.equal(reservedTurn.status,400);assert.equal((await reservedTurn.json() as any).error,'reserved_launch_field');
});

test('host launch refusal terminally fails an unclaimed offer with a visible reason',async()=>{
 const f=fixture(),sessionId='workspace-label-refused',epoch=await startOffered(f,sessionId),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,
  operation_id:'op-'+sessionId,stage:'host_launch',reason:'workspace_label_unavailable'}));
 const row=f.database.prepare('SELECT state,native_id FROM sessions WHERE id=?').get(sessionId) as any;
 assert.equal(row.state,'failed');assert.equal(row.native_id,null);
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(sessionId) as any).reason,'workspace_label_unavailable');
 assert.equal(f.events.at(-1)?.path,'/_internal/reaped');
 assert.equal(f.events.at(-1)?.body.epoch,epoch);assert.equal(f.events.at(-1)?.body.reason,'host_launch_refused');
 assert.equal(f.events.at(-1)?.body.failure_reason,'workspace_label_unavailable');
 assert.equal(f.events.at(-1)?.body.launch_failed,true);
 // A workspace/request refusal is not an engine fault: the engine stays routable.
 assert.equal((await (await f.call('/_internal/routing')).json() as any).unhealthy_engines,undefined);
 // An untyped host launch failure marks the engine unhealthy on this machine.
 const other='untyped-host-failure',otherEpoch=await startOffered(f,other);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:other,
  operation_id:'op-'+other,epoch:otherEpoch,stage:'host_launch',reason:'opaque_untyped_failure'}));
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(other) as any).reason,'host_operation_failed');
 const unhealthy=(await (await f.call('/_internal/routing')).json() as any).unhealthy_engines;
 assert.deepEqual(unhealthy?.map((row:any)=>[row.engine,row.reason,row.session_id]),[['codex','host_operation_failed',other]]);
 const detached='detached-plain-dir',detachedEpoch=await startOffered(f,detached);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:detached,
  operation_id:'op-'+detached,epoch:detachedEpoch,stage:'host_launch',reason:'detached_worktree_requires_git_repository',
  detail:'Detached git worktree requires a git repository.'}));
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(detached) as any).reason,'detached_worktree_requires_git_repository');
 assert.equal(f.events.at(-1)?.body.failure_reason,'detached_worktree_requires_git_repository');
 assert.equal(f.events.at(-1)?.body.detail,'Detached git worktree requires a git repository.');
 const shown=await (await f.call('/api/sessions/'+detached,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})})).json() as any;
 assert.equal(shown.session.attention.reason,'detached_worktree_requires_git_repository');
 assert.equal(shown.session.attention.detail,'Detached git worktree requires a git repository.');
});

test('host_launch claim_ack_unverified does not fail an offered session and clears when native starts',async()=>{
 const f=fixture(),sessionId='claim-ack-unverified-nonfatal',epoch=await startOffered(f,sessionId),frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const eventCountBefore=f.events.length;
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,
  operation_id:'op-'+sessionId,epoch,stage:'host_launch',reason:'claim_ack_unverified',detail:'Claim acknowledgement is unverified.'}));
 const offeredRow=f.database.prepare('SELECT state,native_id FROM sessions WHERE id=?').get(sessionId) as any;
 assert.equal(offeredRow.state,'offered');assert.equal(offeredRow.native_id,null);
 assert.equal(f.events.length,eventCountBefore);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:sessionId,epoch}));
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'claimed');
 assert.equal((await f.call('/api/sessions/'+sessionId+'/started','POST',{operation_id:'op-'+sessionId,epoch,native_id:'11111111-2222-4333-8444-555555555599'})).status,201);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'running');
 assert.equal(f.database.prepare("SELECT reason FROM attention WHERE session_id=? AND reason='claim_ack_unverified'").get(sessionId),undefined);
});

test('running antigravity first-run block raises named attention and fails finish loudly',async()=>{
 const f=fixture(),sessionId='agy-tos-blocked',nativeId='11111111-2222-3333-4444-555555555555';
 const epoch=await startClaimed(f,sessionId,nativeId);
 const admittedAt=Date.now();
 f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(
  JSON.stringify({workspace:'/tmp',engine:'antigravity',model:'gemini-4-hydrogen-medium',prompt:'test work',interactive:true,timeout_seconds:1800}),sessionId);
 f.database.prepare('INSERT INTO launch_admissions(operation_id,session_id,epoch,observed_at) VALUES(?,?,?,?)').run('op-'+sessionId,sessionId,epoch,admittedAt);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,
  operation_id:'op-'+sessionId,epoch,stage:'host_runtime',reason:'antigravity_first_run_blocked'}));
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(sessionId) as any).reason,'antigravity_first_run_blocked');
 const finished=await f.call(`/api/sessions/${sessionId}/finish`,'POST',{
  operation_id:'op-'+sessionId,epoch,native_id:nativeId,exit_code:143,native_exit_confirmed:true,
  failure_reason:'antigravity_first_run_blocked',
  evidence:{source:'aplexer_status',native_identity:{id:nativeId,tag:'task-hub2-'+sessionId,workspace:'/tmp'},
   containment_empty:true,native_exit:{code:143,exited_at_ms:admittedAt+1000},
   native_deadline:{deadline_ms:admittedAt+1800*1000,exceeded:false},launcher_state:'finalized'},
 });
 assert.equal(finished.status,201);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'failed');
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(sessionId) as any).reason,'antigravity_first_run_blocked');
 assert.equal(f.events.at(-1)?.body.failure_reason,'antigravity_first_run_blocked');
 assert.equal(f.events.at(-1)?.body.detail,'Antigravity is blocked on first-run onboarding or Terms of Service.');
});

test('authentication refusal from an unclaimed offer routes to model fallback',async()=>{
 const f=fixture(),sessionId='auth-refused-offer';await startOffered(f,sessionId);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,
  operation_id:'op-'+sessionId,reason:'provider_auth_failed'}));
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'expired');
 assert.equal((f.database.prepare('SELECT state FROM machine_session_operations WHERE operation_id=?').get('op-'+sessionId) as any).state,'expired');
 assert.equal(f.events.at(-1)?.path,'/_internal/auth-fallback');
 assert.equal(f.events.at(-1)?.body.reason,'provider_auth_failed');
});

test('command and mailbox diagnostics never settle a matching launch attempt',async()=>{
 const f=fixture(),sessionId='command-error-on-claim',epoch=await startClaimed(f,sessionId,null);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 const before=f.events.length;
 for(const diagnostic of [
  {stage:'host_command',reason:'provider_auth_failed'},
  {message_id:'legacy-mail-id',reason:'workspace_label_unavailable'},
  {stage:'future_stage',reason:'host_operation_failed'},
 ]){
  await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,
   operation_id:'op-'+sessionId,...diagnostic}));
  assert.deepEqual({...f.database.prepare('SELECT state,epoch,native_id FROM sessions WHERE id=?').get(sessionId)},
   {state:'claimed',epoch,native_id:null});
  assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(sessionId) as any).reason,diagnostic.reason);
  assert.equal(f.events.length,before);
 }
});

test('live reaper fails an expired claimed no-native launch without slot accounting',async()=>{
 const f=fixture(),epoch=await startClaimed(f,'orphan-session',null);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-3*60_000,Date.now()-3*60_000,'orphan-session');
 const dry=await f.call('/_internal/reap','POST',{dry_run:true});assert.equal(dry.status,200);
 const preview=await dry.json() as any;assert.equal(preview.reaped,0);assert.equal(preview.candidates[0].session_id,'orphan-session');
 assert.equal((f.database.prepare('SELECT state,epoch FROM sessions WHERE id=?').get('orphan-session') as any).state,'claimed');
 const live=await f.call('/_internal/reap','POST',{dry_run:false});const result=await live.json() as any;
 assert.equal(live.status,200);assert.equal(result.reaped,1);assert.equal(result.active_count,0);assert.equal(result.active_count_after,0);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('orphan-session') as any).state,'failed');
 assert.equal(f.events.at(-1)?.path,'/_internal/reaped');assert.equal(f.events.at(-1)?.body.epoch,epoch);
 assert.equal(f.events.at(-1)?.body.reason,'launch_timeout_no_native');
 assert.equal(f.database.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name='machine_active'").get(),undefined);
 assert.equal(f.database.prepare('PRAGMA table_info(machines)').all().some((row:any)=>row.name==='active_session_id'),false);
 assert.equal(f.database.prepare('PRAGMA table_info(machine_capabilities)').all().some((row:any)=>row.name==='resources_json'),false);
});

test('an uncertain host launch refusal names its typed reason on the later launch timeout (intake cfd5d97a)',async()=>{
 const f=fixture(),sessionId='uncertain-launch-refused',epoch=await startClaimed(f,sessionId,null);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:sessionId,operation_id:'op-'+sessionId,
  stage:'host_launch_uncertain',reason:'native_start_refused',
  detail:'Launch preparation was refused. (reason=startup_containment_unconfirmed exit_code=1)'}));
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'claimed','uncertain diagnostics never settle the attempt');
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-10*60_000,Date.now()-10*60_000,sessionId);
 const live=await f.call('/_internal/reap','POST',{dry_run:false});assert.equal(live.status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'failed');
 const receipt=f.events.at(-1)?.body;
 assert.equal(receipt?.reason,'launch_timeout_no_native');assert.equal(receipt?.epoch,epoch);
 assert.equal(receipt?.failure_reason,'native_start_refused');
 assert.equal(receipt?.detail,'Launch preparation was refused. (reason=startup_containment_unconfirmed exit_code=1)');
 // Intake 5d958e2d: the session itself (what `hub sessions start --wait` prints) names the host cause too.
 const shown=await (await f.call('/api/sessions/'+sessionId,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})})).json() as any;
 assert.equal(shown.session.attention.reason,'launch_timeout_no_native');
 assert.equal(shown.session.attention.host_cause,'native_start_refused');
 assert.equal(shown.session.attention.detail,'native_start_refused: Launch preparation was refused. (reason=startup_containment_unconfirmed exit_code=1)');
});

test('a launch timeout without a host diagnostic carries no invented cause',async()=>{
 const f=fixture(),sessionId='timeout-without-diagnostic';await startClaimed(f,sessionId,null);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-10*60_000,Date.now()-10*60_000,sessionId);
 assert.equal((await f.call('/_internal/reap','POST',{dry_run:false})).status,200);
 const receipt=f.events.at(-1)?.body;
 assert.equal(receipt?.reason,'launch_timeout_no_native');assert.equal(receipt?.failure_reason,undefined);assert.equal(receipt?.detail,undefined);
});

test('stale host snapshots still time out a claimed launch without a native identity visibly',async()=>{
 const f=fixture();await startClaimed(f,'orphan-on-stale-host',null);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-10*60_000,Date.now()-10*60_000,'orphan-on-stale-host');
 f.database.prepare('UPDATE machine_liveness SET observed_at=? WHERE singleton=1').run(Date.now()-LIVE_SNAPSHOT_TTL_MS-1);
 const response=await f.call('/_internal/reap','POST',{dry_run:false}),report=await response.json() as any;
 assert.equal(report.skipped,'host_liveness_stale');assert.equal(report.reaped,1);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('orphan-on-stale-host') as any).state,'failed');
 assert.equal((f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get('orphan-on-stale-host') as any).reason,'launch_timeout_no_native');
 assert.equal(f.events.at(-1)?.path,'/_internal/reaped');assert.equal(f.events.at(-1)?.body.reason,'launch_timeout_no_native');
 assert.equal((await f.call('/_internal/live-sessions')).status,200);
});

test('a fresh launching snapshot holds the no-native reap until progress goes stale (DHOE-126)',async()=>{
 const f=fixture();await startClaimed(f,'launching-without-native',null);
 const now=Date.now();assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:'launching-without-native',native_id:null,phase:'launching',last_activity_at:now,exit_code:null,containment_empty:false,
 }]})).status,200);
 f.database.prepare("INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at) VALUES('expired-capture','launching-without-native','h1',1,'capture-old','capture-digest','capture',NULL,'pending',NULL,?,?)").run(now-10_000,now-10_000);
 f.database.prepare("INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at) VALUES('expired-stop','launching-without-native','h1',1,'stop-old','stop-digest','stop',NULL,'pending',NULL,?,?)").run(now-5_000,now-5_000);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(now-3*60_000,now-3*60_000,'launching-without-native');
 // Fresh launching evidence: the host is still spawning, so the reap holds and queues no unacknowledgeable stop.
 const held=await f.call('/_internal/reap','POST',{dry_run:false}),heldReport=await held.json() as any;
 assert.equal(held.status,200);assert.equal(heldReport.reaped,0);assert.equal(heldReport.stop_requested,0);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('launching-without-native') as any).state,'claimed');
 // Once the snapshot goes stale the timeout still fires and settles the commands.
 f.database.prepare('UPDATE native_sessions SET observed_at=? WHERE session_id=?').run(now-LIVE_SNAPSHOT_TTL_MS-1,'launching-without-native');
 const response=await f.call('/_internal/reap','POST',{dry_run:false}),report=await response.json() as any;
 assert.equal(response.status,200);assert.equal(report.reaped,1);assert.equal(report.stop_requested,0);
 assert.equal(report.actions[0].action,'marked_failed');assert.equal(report.actions[0].reason,'launch_timeout_no_native');
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('launching-without-native') as any).state,'failed');
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get('expired-capture') as any).state,'failed');
 assert.equal((f.database.prepare("SELECT state FROM session_commands WHERE id=?").get('expired-stop') as any).state,'failed');
 assert.equal(JSON.parse((f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get('expired-stop') as any).result_json).error,'stop_unconfirmed');
 assert.equal(f.events.at(-1)?.path,'/_internal/reaped');assert.equal(f.events.at(-1)?.body.launch_failed,true);
});

test('a launching snapshot past the queue cap still times out (DHOE-126)',async()=>{
 const f=fixture();await startClaimed(f,'launching-past-cap',null);
 const now=Date.now();assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:'launching-past-cap',native_id:null,phase:'launching',last_activity_at:now,exit_code:null,containment_empty:false,
 }]})).status,200);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(now-HOST_LAUNCH_QUEUE_MAX_MS-1000,now-3*60_000,'launching-past-cap');
 const response=await f.call('/_internal/reap','POST',{dry_run:false}),report=await response.json() as any;
 assert.equal(response.status,200);assert.equal(report.reaped,1);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('launching-past-cap') as any).state,'failed');
});

test('stop bypasses a pending fenced capture and settles it after terminal confirmation',async()=>{
 const f=fixture(),sessionId='claimed-stop',epoch=await startClaimed(f,sessionId,null),now=Date.now();
 const insert=f.database.prepare("INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at) VALUES(?,?,?,?,?,?,? ,NULL,'pending',NULL,?,?)");
 insert.run('pending-capture',sessionId,'h1',epoch,'capture-key','capture-digest','capture',now-1000,now-1000);
 const frames:any[]=[];f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))});
 const operator={id:'human:operator',kind:'operator',scopes:['operator:admin']};
 const response=await f.call(`/api/sessions/${sessionId}/commands`,'POST',{kind:'stop',key:'operator-stop'},
  {'x-hub2-actor':JSON.stringify(operator)});
 assert.equal(response.status,201);
 assert.equal(frames.at(-1)?.type,'session.command');assert.equal(frames.at(-1)?.command?.kind,'stop');
 const stop=frames.at(-1).command;
 assert.equal((await f.call(`/api/sessions/${sessionId}/commands/${stop.id}/ack`,'POST',{epoch,result:{stopped:true,evidence:'dispatch_fenced'}})).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'stopped');
 const replay=await f.call(`/api/sessions/${sessionId}/commands`,'POST',{kind:'stop',key:'operator-stop'},
  {'x-hub2-actor':JSON.stringify(operator)}),replayed=await replay.json() as any;
 assert.equal(replay.status,200);assert.equal(replayed.replayed,true);assert.equal(replayed.command.id,stop.id);assert.equal(frames.length,1);
 const capture=f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get('pending-capture') as any;
 assert.equal(capture.state,'failed');assert.equal(JSON.parse(capture.result_json).error,'session_ended_before_command_execution');
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(stop.id) as any).state,'acked');
 assert.equal(f.events.at(-1)?.path,'/_internal/stopped');assert.equal(f.events.at(-1)?.body.reason,'stop_confirmed');
});

test('a retry supersedes old commands and only sends stops fenced to the current epoch',async()=>{
 const f=fixture(),sessionId='stop-epoch',oldEpoch=await startClaimed(f,sessionId,null),oldNow=Date.now();
 const operator={id:'human:operator',kind:'operator',scopes:['operator:admin']};
 const oldStop=await f.call(`/api/sessions/${sessionId}/commands`,'POST',{kind:'stop',key:'old-stop'},
  {'x-hub2-actor':JSON.stringify(operator)});
 assert.equal(oldStop.status,201);const oldCommand=(await oldStop.json() as any).command;
 f.database.prepare('UPDATE session_commands SET created_at=?,updated_at=? WHERE id=?').run(oldNow-1000,oldNow-1000,oldCommand.id);
 f.database.prepare("UPDATE sessions SET state='expired' WHERE id=?").run(sessionId);
 f.clearCache();
 const prior=f.database.prepare('SELECT state,dispatch_id,request_digest,machine_id,attempt,epoch FROM sessions WHERE id=?').get(sessionId) as any;
 assert.equal(prior.state,'expired');assert.equal(prior.dispatch_id,'dispatch-'+sessionId);assert.equal(prior.request_digest,'digest-'+sessionId);
 assert.equal(prior.machine_id,'h1');assert.equal(prior.attempt+1,1);assert.equal(prior.epoch,oldEpoch);
 const retried=await f.call('/_internal/reserve','POST',{operation_id:'op-'+sessionId+':1',dispatch_id:'dispatch-'+sessionId,
  attempt:1,session_id:sessionId,project_id:'project-test',intake_id:'intake-'+sessionId,machine_id:'h1',
  request_digest:'digest-'+sessionId,title:'test session',acceptance_criteria:['test'],account_id:'codex',retry_epoch:oldEpoch,
  launch:{workspace:'/tmp',engine:'codex',model:'gpt-6.1-sol',prompt:'test work',interactive:false}});
 assert.equal(retried.status,200,JSON.stringify(await retried.clone().json()));const retryEpoch=(await retried.json() as any).epoch;
 assert(retryEpoch>oldEpoch);
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(oldCommand.id) as any).state,'failed');
 assert.equal(JSON.parse((f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get(oldCommand.id) as any).result_json).error,'session_epoch_superseded');
 f.database.prepare("UPDATE sessions SET state='claimed' WHERE id=?").run(sessionId);
 f.clearCache();
 const frames:any[]=[];f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))});
 const reusedKey=await f.call(`/api/sessions/${sessionId}/commands`,'POST',{kind:'stop',key:'old-stop'},
  {'x-hub2-actor':JSON.stringify(operator)});
 assert.equal(reusedKey.status,409);assert.equal((await reusedKey.json() as any).error,'idempotency_conflict');
 const response=await f.call(`/api/sessions/${sessionId}/commands`,'POST',{kind:'stop',key:'current-epoch-stop'},
  {'x-hub2-actor':JSON.stringify(operator)});
 assert.equal(response.status,201);const created=(await response.json() as any).command;
 assert.equal(frames.at(-1)?.command?.id,created.id);assert.equal(frames.at(-1)?.command?.epoch,retryEpoch);
 assert.equal(frames.at(-1)?.command?.pre_native,true);
});

test('capture is refused before a claimed session has a native identity',async()=>{
 const f=fixture();await startClaimed(f,'claimed-capture',null);
 const operator={id:'human:operator',kind:'operator',scopes:['operator:admin']};
 const response=await f.call('/api/sessions/claimed-capture/commands','POST',{kind:'capture',key:'capture-too-early'},
  {'x-hub2-actor':JSON.stringify(operator)});
 assert.equal(response.status,409);assert.equal((await response.json() as any).error,'session_not_running');
 assert.equal((f.database.prepare('SELECT COUNT(*) AS count FROM session_commands WHERE session_id=?').get('claimed-capture') as any).count,0);
});

test('stop immediately settles unclaimed offered and expired sessions without a host command',async()=>{
 const operator={id:'human:operator',kind:'operator',scopes:['operator:admin']};
 for(const state of ['offered','expired']){
  const f=fixture(),sessionId=`${state}-stop`,epoch=await startClaimed(f,sessionId,null);
  f.database.prepare('UPDATE sessions SET state=?,native_id=NULL,offer_expires_at=NULL WHERE id=?').run(state,sessionId);
  f.clearCache();
  const path=`/api/sessions/${sessionId}/commands`,headers={'x-hub2-actor':JSON.stringify(operator)};
  const response=await f.call(path,'POST',{kind:'stop',key:'stop-before-native'},headers),data=await response.json() as any;
  assert.equal(response.status,201,JSON.stringify(data));assert.equal(data.command.kind,'stop');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(sessionId) as any).state,'stopped');
  const command=f.database.prepare('SELECT state,result_json,epoch FROM session_commands WHERE session_id=?').get(sessionId) as any;
  assert.equal(command.state,'acked');assert.equal(command.epoch,epoch);assert.equal(JSON.parse(command.result_json).stopped,true);
  assert.equal((f.database.prepare('SELECT phase FROM native_sessions WHERE session_id=?').get(sessionId) as any).phase,'missing');
  assert.equal(f.events.at(-1)?.path,'/_internal/stopped');assert.equal(f.events.at(-1)?.body.reason,'stop_confirmed');
  assert.equal(f.events.filter(event=>event.path==='/_internal/stopped').length,1);
  const replay=await f.call(path,'POST',{kind:'stop',key:'stop-before-native'},headers);
  assert.equal(replay.status,200);assert.equal((await replay.json() as any).replayed,true);
  assert.equal((f.database.prepare('SELECT COUNT(*) AS count FROM session_commands WHERE session_id=?').get(sessionId) as any).count,1);
 }
});

test('a bounded fresh snapshot does not close an omitted running session',async()=>{
 const f=fixture();await startClaimed(f,'missing-native-session','native-missing');
 const response=await f.call('/_internal/reap','POST',{dry_run:false}),report=await response.json() as any;
 assert.equal(response.status,200);assert.equal(report.reaped,0);assert.equal(report.stop_requested,0,JSON.stringify(report));
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('missing-native-session') as any).state,'running');
 assert.equal((f.database.prepare("SELECT COUNT(*) AS count FROM session_commands WHERE session_id=? AND kind='stop'").get('missing-native-session') as any).count,0);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
});

test('a running attempt becomes lost only after five minutes without host inventory',async()=>{
 const f=fixture(1),session='lost-running',nativeId='native-lost',epoch=await startClaimed(f,session,nativeId);
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const started=Date.now()-HOST_INVENTORY_LOST_MS-100;
 const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
 f.database.prepare('UPDATE sessions SET updated_at=?,launch_json=? WHERE id=?').run(started,JSON.stringify({...launch,timeout_seconds:1800}),session);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,started);
 f.database.prepare('UPDATE machine_liveness SET observed_at=? WHERE singleton=1').run(started+15_000);
 f.clearCache();
 const before=await f.call('/_internal/reap','POST',{dry_run:false});
 assert.equal((await before.json() as any).lost,0);
 await f.machine.alarm();
 assert.equal(f.alarm,started+15_000+HOST_INVENTORY_LOST_MS);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');

 f.database.prepare('UPDATE machine_liveness SET observed_at=? WHERE singleton=1').run(started);
 f.clearCache();
 const pending=await f.call('/api/sessions/'+session+'/commands','POST',{key:'stop-before-loss',kind:'stop'},actor);
 assert.equal(pending.status,201);
 const dry=await f.call('/_internal/reap','POST',{dry_run:true});
 assert((await dry.json() as any).candidates.some((entry:any)=>entry.session_id===session&&entry.reason==='host_inventory_stale'));
 const result=await f.call('/_internal/reap','POST',{dry_run:false});
 assert.equal((await result.json() as any).lost,1);
 const view=await f.call('/api/sessions/'+session,'GET',undefined,actor);
 assert.equal((await view.json() as any).session.state,'lost');
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
 const replay=await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:nativeId});
 assert.deepEqual(await replay.json(),{ok:true,duplicate:true,state:'lost'});
 const commands=await f.call('/api/sessions/'+session+'/commands','GET',undefined,actor);
 assert.equal((await commands.json() as any).commands[0].ack.confirmed_exit,false);
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:session,native_id:nativeId,phase:'running',last_activity_at:Date.now(),exit_code:null,containment_empty:false,
 }]})).status,200);
 const snapshot=await f.call('/_internal/live-sessions');
 const nativeView=(await snapshot.json() as any).sessions[0];
 assert.equal(nativeView.phase,'running');
 assert.equal(nativeView.managed_state,'lost');
 assert.equal(isLiveActiveSession(nativeView),true);
 const frames:any[]=[];
 f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),
  send:(value:string)=>frames.push(JSON.parse(value))});
 const stopUrl='/api/sessions/'+session+'/commands';
 const stopping=await f.call(stopUrl,'POST',{key:'stop-after-reconnect',kind:'stop'},actor);
 assert.equal(stopping.status,201);
 const {command}=await stopping.json() as any;
 assert(frames.some(frame=>frame.type==='session.command'&&frame.command.id===command.id));
 const stopAck=await f.call(stopUrl+'/'+command.id+'/ack','POST',{epoch,result:{stopped:true,evidence:'native_exit',native_id:nativeId}});
 assert.equal(stopAck.status,200);
 const confirmed=await f.call('/api/sessions/'+session,'GET',undefined,actor);
 assert.deepEqual((({state,stop_confirmed})=>({state,stop_confirmed}))((await confirmed.json() as any).session),
  {state:'lost',stop_confirmed:true});
 assert.equal(f.events.some(event=>event.path==='/_internal/stopped'),false);
 const finish={operation_id:'op-'+session,epoch,native_id:nativeId,exit_code:0,native_exit_confirmed:true,evidence:{
  source:'aplexer_retirement',containment_empty:true,native_identity:{id:nativeId,tag:'task-hub2-'+session,workspace:launch.workspace},
  native_deadline:{deadline_ms:started+1800_000,exceeded:false},native_exit:{code:0,exited_at_ms:Date.now()},
 }};
 f.database.prepare("UPDATE machine_outbox SET state='dead_letter',attempt=10 WHERE kind='lost'").run();
 f.clearCache();
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 const revived=f.database.prepare("SELECT state,attempt FROM machine_outbox WHERE kind='lost'").get();
 assert.deepEqual({...revived},{state:'pending',attempt:0});
 assert.equal((await (await f.call('/api/sessions/'+session+'/finish','POST',finish)).json() as any).duplicate,true);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'lost');
 assert.equal(f.events.some(event=>event.path==='/_internal/finish'),false);
 assert.equal(f.revocations.length,1);
 f.database.prepare("UPDATE machine_outbox SET next_action_at=? WHERE kind='lost'").run(Date.now()-1);
 f.clearCache();
 await f.machine.alarm();
 assert.equal(f.revocations.length,2);
 assert.equal(f.revocations[1].reason,'host_inventory_stale');
 assert.equal(f.events.at(-1)?.path,'/_internal/reaped');
 assert.equal(f.events.at(-1)?.body.lost,true);
 assert.equal(f.events.at(-1)?.body.stopped,undefined);
 assert.equal(f.events.at(-1)?.body.epoch,epoch);
});

test('dead native pane receives a stop command and confirmed exit releases state immediately',async()=>{
 const f=fixture(),epoch=await startClaimed(f,'dead-session','native-dead'),now=Date.now();
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:'dead-session',native_id:'native-dead',phase:'dead',last_activity_at:now-1000,exit_code:1,containment_empty:false,
 }]})).status,200);
 const response=await f.call('/_internal/reap','POST',{dry_run:false});const report=await response.json() as any;
 assert.equal(report.stop_requested,1,JSON.stringify(report));assert.equal(report.reaped,0);
 const command=f.database.prepare("SELECT id,epoch FROM session_commands WHERE session_id=? AND kind='stop' AND state='pending'").get('dead-session') as any;
 assert(command);assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('dead-session') as any).state,'running');
 const ack=await f.call(`/api/sessions/dead-session/commands/${command.id}/ack`,'POST',{epoch, result:{stopped:true}});
 assert.equal(ack.status,200);assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('dead-session') as any).state,'stopped');
 assert.equal(f.events.at(-1)?.path,'/_internal/stopped');assert.equal(f.events.at(-1)?.body.reason,'stop_confirmed');
});


test('an unclaimed offer has one terminal acceptance deadline and never requeues',async()=>{
 const f=fixture(),session='silent-host';await startOffered(f,session);
 const accepted=Date.now()-120_001;
 f.database.prepare('UPDATE sessions SET created_at=?,offer_expires_at=? WHERE id=?').run(accepted,accepted+120_000,session);
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'failed');
 assert.equal(f.events.at(-1)?.body.reason,'host_no_response');
 assert.ok(!f.events.some(event=>event.path==='/_internal/requeue'));
});

test('t4016u: a burst start the host reports as queued waits under its lease, reads queued on host, then launches',async()=>{
 const f=fixture(),frames:any[]=[],admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const queued='burst-queued',epoch=await startOffered(f,queued);
 // Old enough that the ordinary 2 minute grace has lapsed.
 const created=Date.now()-150_000;
 f.database.prepare('UPDATE sessions SET created_at=?,offer_expires_at=? WHERE id=?').run(created,created+120_000,queued);f.clearCache();
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:queued,epoch,operation_id:'op-'+queued,depth:3,cause:'launch_slots'}));
 const reply=frames.find(frame=>frame.type==='offer_queued');
 assert.equal(reply.session_id,queued);assert.ok(reply.expires_at>Date.now()+60_000,'the queued offer lease is extended');
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(queued) as any).state,'offered','queued start must not fail');
 assert.ok(!f.events.some(event=>event.path==='/_internal/reaped'),'no launch failure reported for a queued start');
 const view=(await (await f.call('/api/sessions/'+queued,'GET',undefined,admin)).json() as any).session;
 assert.equal(view.start_state,'queued_on_host');assert.equal(view.host_queue.state,'queued');assert.equal(view.attention.reason,'host_launch_queued');
 // The slot frees: the host claims it and gets the full launch grace from the claim.
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:queued,epoch}));
 assert.ok(frames.some(frame=>frame.type==='ack'&&frame.session_id===queued),'a lease-extended offer is still claimable');
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(queued) as any).state,'claimed');
 const started=await f.call('/api/sessions/'+queued+'/started','POST',{operation_id:'op-'+queued,epoch,native_id:'00000000-0000-4000-8000-000000004016'});
 assert.equal(started.status,201);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(queued) as any).state,'running');
 assert.equal(f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(queued),undefined,'queued attention clears on start');

 // Without fresh reports the lease lapses and the ordinary timeout applies.
 const silent='burst-silent',silentEpoch=await startOffered(f,silent);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:silent,epoch:silentEpoch,depth:1,cause:'launch_slots'}));
 f.database.prepare('UPDATE sessions SET created_at=?,offer_expires_at=? WHERE id=?').run(Date.now()-300_000,Date.now()-1,silent);
 f.database.prepare('UPDATE attention SET observed_at=? WHERE session_id=?').run(Date.now()-91_000,silent);f.clearCache();
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(silent) as any).state,'failed');
 // And the overall queue wait is bounded even while the host keeps reporting.
 const capped='burst-capped',cappedEpoch=await startOffered(f,capped);
 f.database.prepare('UPDATE sessions SET created_at=? WHERE id=?').run(Date.now()-31*60_000,capped);f.clearCache();
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:capped,epoch:cappedEpoch,depth:1,cause:'launch_slots'}));
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(capped) as any).state,'failed');
});

test('t4192u: host ram-headroom queue reports name the real admission headroom',async()=>{
 const f=fixture(),frames:any[]=[],admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);
 const session='ram-queued',epoch=await startOffered(f,session);
 const created=Date.now()-150_000;
 f.database.prepare('UPDATE sessions SET created_at=?,offer_expires_at=? WHERE id=?').run(created,created+120_000,session);f.clearCache();
 const admission={available_mb:15600,floor_mb:10240,charged_mb:4500,allowance_mb:1500,remaining_mb:4100};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:session,epoch,operation_id:'op-'+session,depth:0,cause:'ram_headroom',admission}));
 const view=(await (await f.call('/api/sessions/'+session,'GET',undefined,admin)).json() as any).session;
 assert.equal(view.start_state,'queued_on_host');
 assert.deepEqual(view.host_queue.admission,admission);
 assert.ok(String(view.host_queue.detail).includes('4100 MiB remaining'));
 assert.ok(String(view.host_queue.detail).includes('available 15600 MiB'));
 assert.deepEqual(view.attention.admission,admission);
 assert.ok(String(view.attention.detail).includes('charged 4500 MiB'));
 const stored=f.database.prepare('SELECT message_id FROM attention WHERE session_id=?').get(session) as any;
 assert.equal(stored.message_id,'available_mb=15600 floor_mb=10240 charged_mb=4500 allowance_mb=1500 remaining_mb=4100');
 const bad='ram-bad',badEpoch=await startOffered(f,bad);
 f.database.prepare('UPDATE sessions SET created_at=? WHERE id=?').run(created,bad);f.clearCache();
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:bad,epoch:badEpoch,depth:0,cause:'ram_headroom',admission:{available_mb:-1}}));
 const badView=(await (await f.call('/api/sessions/'+bad,'GET',undefined,admin)).json() as any).session;
 assert.equal(badView.start_state,'queued_on_host');
 assert.equal(badView.host_queue.admission,undefined);
});

test('8286f261: queued RAM admission keeps physical total and shortfall from current hosts',async()=>{
 const f=fixture(),admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 const session='ram-queued-shortfall',epoch=await startOffered(f,session);
 const created=Date.now()-150_000;
 f.database.prepare('UPDATE sessions SET created_at=?,offer_expires_at=? WHERE id=?').run(created,created+120_000,session);f.clearCache();
 const admission={available_mb:9179,floor_mb:5442,charged_mb:1500,allowance_mb:1500,remaining_mb:6179,total_mb:32655,shortfall_mb:0};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_queued',session_id:session,epoch,operation_id:'op-'+session,depth:0,cause:'ram_headroom',admission}));
 const view=(await (await f.call('/api/sessions/'+session,'GET',undefined,admin)).json() as any).session;
 assert.deepEqual(view.host_queue.admission,admission);
 assert.ok(String(view.host_queue.detail).includes('available 9179 MiB of 32655 MiB total'));
 const stored=f.database.prepare('SELECT message_id FROM attention WHERE session_id=?').get(session) as any;
 assert.equal(stored.message_id,'available_mb=9179 floor_mb=5442 charged_mb=1500 allowance_mb=1500 remaining_mb=6179 total_mb=32655 shortfall_mb=0');
});

test('claim timestamps cannot extend the original start deadline',async()=>{
 const f=fixture(),session='late-claim';await startClaimed(f,session,null);
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-120_001,Date.now(),session);
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'failed');
 assert.equal(f.events.at(-1)?.body.reason,'launch_timeout_no_native');
});


test('pre-native stop accepts only qualified evidence and keeps an unconfirmed session live',async()=>{
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const cases=[
  {result:{stopped:true},state:'failed',sessionState:'claimed'},
  {result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'},state:'failed',sessionState:'claimed'},
  {result:{stopped:true,evidence:'dispatch_fenced'},state:'acked',sessionState:'stopped'},
  {result:{stopped:true,evidence:'native_exit',native_id:'native-qualified'},state:'acked',sessionState:'stopped'},
 ];
 for (const [index,expected] of cases.entries()) {
  const f=fixture(),session='stop-proof-'+index,epoch=await startClaimed(f,session,null);
  const base='/api/sessions/'+session+'/commands';
  const queued=await f.call(base,'POST',{key:'stop-proof',kind:'stop'},actor);
  assert.equal(queued.status,201);
  const {command}=await queued.json() as any;
  const ackPath=base+'/'+command.id+'/ack';
  const body={epoch,result:expected.result};
  assert.equal((await f.call(ackPath,'POST',body)).status,200);
  assert.deepEqual(await (await f.call(ackPath,'POST',body)).json(),{acknowledged:true,duplicate:true});
  const list=await f.call(base,'GET',undefined,actor);
  const {commands}=await list.json() as any;
  assert.equal(commands[0].state,expected.state);
  assert.equal(commands[0].ack.confirmed_exit,expected.state==='acked');
  if (expected.state==='failed') assert.equal(commands[0].ack.reason,'stop_unconfirmed');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,expected.sessionState);
  assert.equal(f.events.some(event=>event.body?.reason==='stop_confirmed'),expected.state==='acked');
 }
});

test('cancel fences a claimed launch and refuses to stop a dispatch that already won',async()=>{
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 for(const dispatchWon of [false,true]){
  const f=fixture(),session='cancel-claimed',epoch=await startClaimed(f,session,null),frames:any[]=[];
  f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(v:string)=>frames.push(JSON.parse(v))});
  const path='/api/sessions/'+session+'/cancel',request={key:'cancel-claimed'};
  const queued=await f.call(path,'POST',request,actor);
  assert.equal(queued.status,202);
  const {command_id:id}=await queued.json() as any;
  assert.equal(frames.at(-1)?.command?.kind,'cancel');
  assert.equal(frames.at(-1)?.command?.pre_native,true);
  const result=dispatchWon ? {stopped:true,evidence:'native_exit',native_id:'native-raced'}
   : {stopped:true,evidence:'dispatch_fenced'};
  assert.equal((await f.call('/api/sessions/'+session+'/commands/'+id+'/ack','POST',{epoch,result})).status,200);
  const replay=await f.call(path,'POST',request,actor);
  assert.equal(replay.status,dispatchWon?409:200);
  const reply=await replay.json() as any;
  assert.equal(reply.cancellation?.effect,dispatchWon?undefined:'no_native_start');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,dispatchWon?'claimed':'stopped');
  assert.equal(f.events.some(e=>e.path==='/_internal/stopped'&&e.body.no_dispatch===true),!dispatchWon);
 }
});

test('cancelling an offer raced by its claim requires a host dispatch fence',async()=>{
 const f=fixture(),session='cancel-raced-claim',epoch=await startOffered(f,session);
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 // The first admission lookup sees the offer. Persist a claim before the
 // stop transaction re-reads the session to decide whether it can stop locally.
 f.onSql((query)=>{
  if(!query.includes('SELECT * FROM session_commands WHERE session_id=? AND request_key=?'))return;
  f.onSql(undefined);
  f.database.prepare("UPDATE sessions SET state='claimed' WHERE id=?").run(session);
  f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());
  f.clearCache();
 });
 const path='/api/sessions/'+session+'/cancel',request={key:'cancel-raced-claim'};
 assert.equal((await f.call(path,'POST',request,actor)).status,409);
 assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)!.state,'claimed');
 assert.equal((await f.call(path,'POST',request,actor)).status,202);
 assert.equal(f.events.some(e=>e.path==='/_internal/stopped'),false);
});

test('managed stop accepts exact census absence without recording a native exit',async()=>{
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const f=fixture(),session='absent-stop',native='11111111-2222-4333-8444-555555555555';
 const epoch=await startClaimed(f,session,native),base='/api/sessions/'+session;
 for(const [index,{complete,containment}] of [
  {complete:false,containment:'linux_cgroup_absent'},
  {complete:true,containment:undefined},
  {complete:true,containment:'linux_cgroup_absent'},
 ].entries()){
  const confirmed=complete&&containment!==undefined;
  const queued=await f.call(base+'/stop','POST',{key:'absent-'+index},actor);
  assert.equal(queued.status,201);
  const {command_id:id}=await queued.json() as any,now=Date.now();
  const result={stopped:true,evidence:'native_absent',native_id:native,containment,absence:{
   source:'aplexer_all_registry_census',complete,match_count:0,workspace:'/tmp',tag:'task-hub2-'+session,
   started_at_ms:now,observed_at_ms:now,row_count:0,sha256:'a'.repeat(64),
  }};
  assert.equal((await f.call(base+'/commands/'+id+'/ack','POST',{epoch,result})).status,200);
  const {commands:[receipt]}=await (await f.call(base+'/commands?command_id='+id,'GET',undefined,actor)).json() as any;
  assert.equal(receipt.state,confirmed?'acked':'failed');
  assert.equal(receipt.ack.confirmed_exit,false);
  assert.equal(receipt.ack.confirmed_absent,confirmed?true:undefined);
 }
 assert.deepEqual({...f.database.prepare('SELECT phase,containment_empty FROM native_sessions WHERE session_id=?').get(session)},
  {phase:'missing',containment_empty:0});
});

test('a legacy pre-native acknowledgment stays unconfirmed after the native ID binds',async()=>{
 const f=fixture(),session='legacy-stop-late-bind',epoch=await startClaimed(f,session,null);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const base='/api/sessions/'+session;
 const queued=await f.call(base+'/commands','POST',{key:'stop-late-bind',kind:'stop'},actor);
 assert.equal(queued.status,201);
 const {command}=await queued.json() as any;
 const started=await f.call(base+'/started','POST',{operation_id:'op-'+session,epoch,native_id:'native-after-delivery'});
 assert.equal(started.status,201);
 assert.equal((await f.call(base+'/commands/'+command.id+'/ack','POST',{epoch,result:{stopped:true}})).status,200);
 const listed=await f.call(base+'/commands','GET',undefined,actor);
 const {commands}=await listed.json() as any;
 assert.equal(commands[0].state,'failed');
 assert.equal(commands[0].ack.confirmed_exit,false);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
});

test('a fresh snapshot missing the native process does not confirm a pending stop',async()=>{
 const f=fixture(),session='stop-absent-from-snapshot';await startClaimed(f,session,'native-missing');
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const base='/api/sessions/'+session;
 const queued=await f.call(base+'/commands','POST',{key:'stop-snapshot-omission',kind:'stop'},actor);
 assert.equal(queued.status,201);
 const {command}=await queued.json() as any;
 assert.equal((await f.call('/_internal/reap','POST',{dry_run:false})).status,200);
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'pending');
 f.database.prepare('UPDATE session_commands SET created_at=? WHERE id=?').run(Date.now()-60_001,command.id);
 await f.machine.alarm();
 const listed=await f.call(base+'/commands','GET',undefined,actor);
 const {commands}=await listed.json() as any;
 assert.equal(commands[0].state,'failed');
 assert.equal(commands[0].ack.reason,'stop_unconfirmed');
 assert.equal(commands[0].ack.confirmed_exit,false);
 assert.equal(f.database.prepare('SELECT phase FROM native_sessions WHERE session_id=?').get(session),undefined);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
 assert.equal((await f.call('/_internal/reap','POST',{dry_run:false})).status,200);
 assert.equal(f.events.some(event=>event.path==='/_internal/stopped'||event.path==='/_internal/reaped'),false);
 const retry=await f.call(base+'/commands','POST',{key:'retry-snapshot-omission',kind:'stop'},actor);
 assert.equal(retry.status,201);
});

test('a formerly admitted expired attempt receives a host stop instead of immediate confirmation',async()=>{
 const f=fixture(),session='expired-admitted',epoch=await startClaimed(f,session,null);
 f.database.prepare("UPDATE sessions SET state='expired' WHERE id=?").run(session);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());
 const messages:any[]=[];
 f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),
  send:(value:string)=>messages.push(JSON.parse(value))});
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const queued=await f.call('/api/sessions/'+session+'/commands','POST',{key:'stop-expired',kind:'stop'},actor);
 assert.equal(queued.status,201);
 const {command}=await queued.json() as any;
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'pending');
 assert(messages.some(message=>message.type==='session.command'&&message.command.pre_native===true&&message.command.id===command.id));
 const ack=await f.call('/api/sessions/'+session+'/commands/'+command.id+'/ack','POST',{epoch,result:{stopped:true,evidence:'dispatch_fenced'}});
 assert.equal(ack.status,200);
 assert.deepEqual(f.revocations.map(row=>[row.operation_id,row.epoch,row.reason]),
   [['op-'+session,epoch,'native_dispatch_not_started']]);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'stopped');
});

test('an authenticated no-dispatch receipt fails the exact admitted launch without native exit evidence',async()=>{
 const f=fixture(),session='no-native-dispatch',epoch=await startClaimed(f,session,null);
 const path='/api/sessions/'+session+'/finish';
 const receipt={operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true};
 assert.equal((await f.call(path,'POST',receipt)).status,409);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now());
 f.clearCache();
 assert.equal((await f.call(path,'POST',{...receipt,epoch:epoch+1})).status,409);
 assert.equal((await f.call(path,'POST',{...receipt,native_exit_confirmed:true})).status,400);
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 const row=f.database.prepare('SELECT state,native_id FROM sessions WHERE id=?').get(session);
 assert.deepEqual({...row},{state:'failed',native_id:null});
 const events=f.events.filter(event=>event.path==='/_internal/reaped');
 assert.equal(events.length,1);
 assert.equal(events[0].body.failure_reason,'native_dispatch_not_started');
 assert.equal(events[0].body.no_dispatch,true);
 assert.equal(events[0].body.native_exit_confirmed,undefined);
});

test('a delayed no-dispatch receipt revokes a superseded admitted attempt without touching its successor',async()=>{
 const f=fixture(),session='no-dispatch-superseded',epoch=await startClaimed(f,session,null);
 const oldOperation='op-'+session;
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(oldOperation,session,epoch,Date.now());
 f.database.prepare("UPDATE machine_session_operations SET state='expired' WHERE operation_id=?").run(oldOperation);
 f.database.prepare("UPDATE sessions SET operation_id='successor',epoch=?,state='running',native_id='successor-native' WHERE id=?").run(epoch+1,session);
 f.clearCache();
 const path='/api/sessions/'+session+'/finish';
 const receipt={operation_id:oldOperation,epoch,native_id:null,launch_failed:true,no_dispatch:true};
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 assert.deepEqual(f.revocations.map(row=>[row.operation_id,row.epoch]),[[oldOperation,epoch]]);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
 assert.deepEqual({...f.database.prepare('SELECT state,native_id FROM sessions WHERE id=?').get(session)},
   {state:'running',native_id:'successor-native'});
});

test('a pending stop ends as stop_unconfirmed after sixty seconds',async()=>{
 const f=fixture(),session='stop-deadline';await startClaimed(f,session,'native-stop');
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const response=await f.call('/api/sessions/'+session+'/commands','POST',{key:'stop-deadline',kind:'stop'},actor);
 assert.equal(response.status,201);const receipt=await response.json() as any;
 f.database.prepare('UPDATE session_commands SET created_at=? WHERE id=?').run(Date.now()-60_001,receipt.command.id);
 await f.machine.alarm();
 const row=f.database.prepare('SELECT state,result_json FROM session_commands WHERE session_id=?').get(session) as any;
 assert.equal(row.state,'failed');assert.equal(JSON.parse(row.result_json).error,'stop_unconfirmed');
});


test('claim records admission so native started needs no separate admission request',async()=>{
 const f=fixture(),session='claim-is-admission',epoch=await startOffered(f,session);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
 f.sockets.push(socket);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch}));
 const result=await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:'native-new'});
 assert.equal(result.status,201,await result.clone().text());
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
});

test('session projections carry host workspace route and timestamp columns for the CLI',async()=>{
 const f=fixture(),session='projection';await startClaimed(f,session,'native-projection');
 const response=await f.call('/api/sessions/'+session,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})});
 assert.equal(response.status,200);const view=(await response.json() as any).session;
 assert.equal(view.start_deadline_at,null,'legacy row must not fabricate a stored deadline');
 const storedDeadline=Date.now()+75_000;
 f.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$.start_deadline_at',?) WHERE id=?").run(storedDeadline,session);
 f.clearCache();
 const stored=await f.call('/api/sessions/'+session,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})});
 assert.equal((await stored.json() as any).session.start_deadline_at,storedDeadline);
 assert.equal(view.host,'h1');assert.equal(view.machine,'h1');assert.equal(view.workspace,'/tmp');
 assert.equal(view.account_id,'codex');assert.equal(view.account,'codex');assert.equal(view.mode,'headless');
 assert.equal(view.managed,true);assert.ok(Number.isFinite(Date.parse(view.created_at)));assert.ok(Number.isFinite(Date.parse(view.updated_at)));
});


test('explicit screen capture survives the durable command queue and remains idempotency bound',async()=>{
 const f=fixture();await startClaimed(f,'screen-session','11111111-1111-4111-8111-111111111111');
 const admin={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
 const receipt=await f.call('/api/sessions/screen-session/capture','POST',{key:'screen-key',mode:'screen'},admin);
 assert.equal(receipt.status,201);const value=await receipt.json() as any;
 assert.equal(value.command.mode,'screen');
 const row=f.database.prepare('SELECT * FROM session_commands WHERE id=?').get(value.command_id) as any;
 assert.equal(row.capture_mode,'screen');assert.equal((f.machine as any).commandView(row).mode,'screen');
 assert.equal((await f.call('/api/sessions/screen-session/capture','POST',{key:'screen-key',mode:'screen'},admin)).status,200);
 assert.equal((await f.call('/api/sessions/screen-session/capture','POST',{key:'screen-key'},admin)).status,409);
 assert.equal((await f.call('/api/sessions/screen-session/capture','POST',{key:'bad-mode',mode:'file'},admin)).status,400);
 const tail=await f.call('/api/sessions/screen-session/capture','POST',{key:'tail-key'},admin);
 assert.equal(tail.status,201);assert.equal((await tail.json() as any).command.mode,undefined);
});

test('latest schema preserves pending version-six commands and adds capture mode',async()=>{
 const f=fixture();await startClaimed(f,'old-command','22222222-2222-4222-8222-222222222222');
 const admin={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
 const response=await f.call('/api/sessions/old-command/capture','POST',{key:'before-upgrade'},admin);
 const created=await response.json() as any;
 f.database.exec('DROP TABLE native_commands; DROP TABLE native_inventory_meta; DROP TABLE native_inventory_rows; DROP TABLE native_inventory_upload; DROP TABLE native_inventory_chunks; ALTER TABLE session_commands DROP COLUMN capture_mode; UPDATE hub2_schema SET version=6');
 const prior=f.machine as any;
 const upgraded=new MachineDO(prior.ctx,prior.env);
 const listed=await upgraded.fetch(new Request('https://machine.test/api/sessions/old-command/commands',{headers:{...header,...admin}}));
 assert.equal(listed.status,200);assert.equal((await listed.json() as any).commands[0].id,created.command_id);
 const row=f.database.prepare('SELECT * FROM session_commands WHERE id=?').get(created.command_id) as any;
 assert.equal(row.capture_mode,null);assert.equal(row.state,'pending');
 assert.equal((f.database.prepare('SELECT version FROM hub2_schema').get() as any).version,11);
});


test('qualified exit after an admitted launch timeout records failure evidence and revokes before forwarding',async()=>{
 const f=fixture(1),session='late-admitted-exit',epoch=await startClaimed(f,session,null),started=Date.now()-120_000;
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,started);
 f.database.prepare("UPDATE sessions SET updated_at=?,created_at=? WHERE id=?").run(started,started,session);
 f.clearCache();
 await f.call('/_internal/reap','POST',{dry_run:false});
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'failed');
 const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
 const timeout=1800;
 f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(JSON.stringify({...launch,timeout_seconds:timeout}),session);
 f.clearCache();
 const native='33333333-3333-4333-8333-333333333333';
 const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
   native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:started+timeout*1000,exceeded:false}};
 const receipt={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,launch_failed:true,evidence};
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,evidence:{...evidence,containment_empty:false}})).status,409);
 const finishResponse=await f.call('/api/sessions/'+session+'/finish','POST',receipt);
 assert.equal(finishResponse.status,202,await finishResponse.text());
 assert.equal(f.events.filter(e=>e.path==='/_internal/finish').length,0);
 f.database.prepare("UPDATE machine_outbox SET next_action_at=? WHERE state='pending'").run(Date.now()-1);
 f.clearCache();
 await f.machine.alarm();
 assert.equal(f.events.filter(e=>e.path==='/_internal/finish').length,1);
 const row=f.database.prepare('SELECT state,native_id,exit_code FROM sessions WHERE id=?').get(session);
 assert.deepEqual({...row},{state:'failed',native_id:native,exit_code:0});
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,exit_code:1})).status,409);
});


test('a genuine qualified exit after a no-native reap is recorded as late evidence, not finish_conflict',async()=>{
 const f=fixture(1),session='late-genuine-exit',epoch=await startClaimed(f,session,null),started=Date.now()-120_000;
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,started);
 f.database.prepare("UPDATE sessions SET updated_at=?,created_at=? WHERE id=?").run(started,started,session);
 f.clearCache();
 await f.call('/_internal/reap','POST',{dry_run:false});
 const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
 f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(JSON.stringify({...launch,timeout_seconds:1800}),session);
 f.clearCache();
 const native='33333333-3333-4333-8333-333333333333';
 const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
   native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:started+1800_000,exceeded:false}};
 // No launch_failed flag: the host's journal saw the native session run and exit.
 const receipt={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence};
 // Stale identity and unqualified proof stay rejected.
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,epoch:epoch+1})).status,409);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,evidence:{...evidence,containment_empty:false}})).status,409);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,evidence:{...evidence,native_identity:{...evidence.native_identity,workspace:'/foreign'}}})).status,409);
 const first=await f.call('/api/sessions/'+session+'/finish','POST',receipt);
 assert.equal(first.status,202,await first.text());
 const row=f.database.prepare('SELECT state,native_id,exit_code FROM sessions WHERE id=?').get(session);
 // The timeout failure stays the outcome; a clean exit never turns it into a completion.
 assert.deepEqual({...row},{state:'failed',native_id:native,exit_code:0});
 f.database.prepare("UPDATE machine_outbox SET next_action_at=? WHERE state='pending'").run(Date.now()-1);
 f.clearCache();await f.machine.alarm();
 const forwarded=f.events.filter(e=>e.path==='/_internal/finish');
 assert.equal(forwarded.length,1);assert.equal(forwarded[0].body.launch_failed,true);
 // Exact replay is a duplicate; different evidence is still a conflict.
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 // A recorded late exit is never reinterpreted as a launch_failed abort.
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,launch_failed:true})).status,409);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...receipt,exit_code:1,evidence:{...evidence,native_exit:{code:1,exited_at_ms:Date.now()}}})).status,409);
});

test('a pending timeout notification cannot delay exact worker revocation after qualified native exit',async()=>{
 const f=fixture(0,3),session='late-exit-project-offline',epoch=await startClaimed(f,session,null),started=Date.now()-120_000;
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,started);
 const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
 f.database.prepare('UPDATE sessions SET updated_at=?,created_at=?,launch_json=? WHERE id=?')
   .run(started,started,JSON.stringify({...launch,timeout_seconds:1800}),session);
 f.clearCache();
 await f.call('/_internal/reap','POST',{dry_run:false});
 const native='33333333-3333-4333-8333-333333333333';
 const evidence={source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
   native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:started+1800_000,exceeded:false}};
 const response=await f.call('/api/sessions/'+session+'/finish','POST',{
   operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,launch_failed:true,evidence});
 assert.equal(response.status,202,await response.text());
 assert.deepEqual(f.revocations.map(row=>[row.operation_id,row.epoch]),[['op-'+session,epoch]]);
 assert.equal(f.events.some(event=>event.path==='/_internal/finish'),false);
 const notification=f.database.prepare('SELECT state FROM machine_outbox WHERE id=?').get('finish:op-'+session) as any;
 assert.equal(notification.state,'pending');
});

function legacyUnobserved(session:string,epoch:number){
 const now=Date.now();
 return {operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,failure_kind:'legacy_census_absent',
  native_outcome:'unconfirmed',evidence:{source:'aplexer_all_registry_census',started_at_ms:now-10,observed_at_ms:now,
   row_count:77,sha256:'a'.repeat(64),complete:true,match_count:0,workspace:'/tmp',
   tag:'task-hub2-'+session,dispatch_provenance:'legacy_unknown'}};
}

test('legacy census absence fails a bound attempt as unconfirmed and revokes before notifying Project',async()=>{
 const f=fixture(1),session='legacy-unobserved',epoch=await startClaimed(f,session,null),receipt=legacyUnobserved(session,epoch);
 receipt.evidence.workspace='/deleted/worktree';
 f.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$.workspace',?) WHERE id=?").run(receipt.evidence.workspace,session);
 f.clearCache();
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now()-100);
 const path='/api/sessions/'+session+'/finish';
 assert.equal((await f.call(path,'POST',receipt)).status,202);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
 const row=f.database.prepare('SELECT state,native_id,evidence_json FROM sessions WHERE id=?').get(session) as any;
 assert.equal(row.state,'failed');assert.equal(row.native_id,null);
 assert.equal(JSON.parse(row.evidence_json).native_outcome,'unconfirmed');
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 const event=f.events.find(event=>event.path==='/_internal/reaped')!;
 assert.equal(event.body.reason,'legacy_launch_unobserved');
 assert.equal(event.body.native_outcome,'unconfirmed');
 assert.equal(event.body.evidence.workspace,'/deleted/worktree');
 assert.equal(event.body.no_dispatch,undefined);assert.equal(event.body.native_exit_confirmed,undefined);
 assert.equal(f.revocations.at(-1).operation_id,receipt.operation_id);assert.equal(f.revocations.at(-1).epoch,epoch);
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 assert.equal(f.events.filter(event=>event.path==='/_internal/reaped').length,1);
 assert.equal((await f.call(path,'POST',{...receipt,evidence:{...receipt.evidence,sha256:'b'.repeat(64)}})).status,409);
 assert.equal(f.database.prepare('SELECT * FROM native_sessions WHERE session_id=?').get(session),undefined);
});

test('legacy absence receipt rejects invented exit, incomplete census and identity mismatches',async()=>{
 const f=fixture(),session='legacy-invalid',epoch=await startClaimed(f,session,null),receipt=legacyUnobserved(session,epoch);
 const path='/api/sessions/'+session+'/finish';
 assert.equal((await f.call(path,'POST',receipt)).status,409);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now()-100);
 f.clearCache();
 for(const invalid of [
  {...receipt,native_exit_confirmed:true},{...receipt,no_dispatch:true},{...receipt,exit_code:0},
  {...receipt,evidence:{...receipt.evidence,complete:false}},
  {...receipt,evidence:{...receipt.evidence,row_count:5001}},
  {...receipt,evidence:{...receipt.evidence,match_count:1}},
  {...receipt,evidence:{...receipt.evidence,tag:'other-session'}},
  {...receipt,evidence:{...receipt.evidence,secret:'must not persist'}},
 ]){
  assert.equal((await f.call(path,'POST',invalid)).status,400);
 }
 assert.equal((await f.call(path,'POST',{...receipt,epoch:epoch+1})).status,409);
 const before=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session);
 const operations=f.database.prepare('SELECT * FROM machine_session_operations WHERE session_id=?').all(session);
 const outboxes=f.database.prepare('SELECT * FROM machine_outbox').all();
 assert.equal((await f.call(path,'POST',{...receipt,evidence:{...receipt.evidence,workspace:'/wrong-worktree'}})).status,409);
 assert.deepEqual(f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session),before);
 assert.deepEqual(f.database.prepare('SELECT * FROM machine_session_operations WHERE session_id=?').all(session),operations);
 assert.deepEqual(f.database.prepare('SELECT * FROM machine_outbox').all(),outboxes);
 assert.equal(f.revocations.length,0);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
 f.database.prepare("UPDATE sessions SET launch_json='{}' WHERE id=?").run(session);
 f.clearCache();
 assert.equal((await f.call(path,'POST',receipt)).status,409);
 assert.equal(f.revocations.length,0);
 f.database.prepare("UPDATE sessions SET launch_json=?,state='running',native_id='bound-native' WHERE id=?").run((before as any).launch_json,session);
 f.clearCache();
 assert.equal((await f.call(path,'POST',receipt)).status,409);
 assert.equal(f.revocations.length,0);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
});

test('a first legacy receipt for a superseded attempt preserves lifecycle and raises a diagnostic alert',async()=>{
 const f=fixture(),session='legacy-superseded',epoch=await startClaimed(f,session,null),receipt=legacyUnobserved(session,epoch);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now()-100);
 f.database.prepare("UPDATE machine_session_operations SET state='expired' WHERE operation_id=?").run(receipt.operation_id);
 f.database.prepare("UPDATE sessions SET operation_id='successor',epoch=?,state='running',native_id='successor-native' WHERE id=?").run(epoch+1,session);
 f.clearCache();
 const before=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session);
 const outboxes=f.database.prepare('SELECT * FROM machine_outbox').all();
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,409);
 assert.deepEqual(f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session),before);
 assert.deepEqual(f.database.prepare("SELECT * FROM machine_outbox WHERE kind<>'finish-dead-letter'").all(),outboxes);
 assert.equal(f.events.filter(event=>event.path==='/_internal/finish-dead-letter').length,1);
 assert.equal(f.revocations.length,0);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
});

test('an already accepted legacy receipt remains replayable after its attempt is superseded',async()=>{
 const f=fixture(),session='legacy-replayed-successor',epoch=await startClaimed(f,session,null),receipt=legacyUnobserved(session,epoch);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now()-100);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 f.database.prepare("UPDATE sessions SET operation_id='successor',epoch=?,state='running',native_id='successor-native',launch_json=? WHERE id=?")
  .run(epoch+1,JSON.stringify({workspace:'/different-successor'}),session);
 f.clearCache();
 const before=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 assert.deepEqual(f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session),before);
 assert.deepEqual(f.revocations.map(value=>[value.operation_id,value.epoch]),[[receipt.operation_id,epoch]]);
 assert.equal(f.events.filter(event=>event.path==='/_internal/reaped').length,1);
});

test('an expired legacy attempt retains its verified history and revokes without notifying a successor Project',async()=>{
 const f=fixture(),session='legacy-expired-history',epoch=await startClaimed(f,session,null),receipt=legacyUnobserved(session,epoch);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(receipt.operation_id,session,epoch,Date.now()-100);
 f.database.prepare("UPDATE sessions SET state='expired' WHERE id=?").run(session);
 f.clearCache();
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',receipt)).status,200);
 const current=f.database.prepare('SELECT state,evidence_json FROM sessions WHERE id=?').get(session) as any;
 assert.equal(current.state,'expired');
 assert.equal(JSON.parse(current.evidence_json).legacy_launch_recovery.native_outcome,'unconfirmed');
 assert.deepEqual(f.revocations.map(value=>[value.operation_id,value.epoch]),[[receipt.operation_id,epoch]]);
 assert.equal(f.events.some(event=>event.path==='/_internal/reaped'),false);
 const outbox=f.database.prepare("SELECT state FROM machine_outbox WHERE kind='legacy-launch-failure'").get() as any;
 assert.equal(outbox.state,'delivered');
});

async function completedHeadless(f:ReturnType<typeof fixture>,session:string,native='11111111-2222-4333-8444-555555555555',complete=true,workspace='/work/retained'){
 const epoch=await startClaimed(f,session,native),started=Date.now()-100;
 const stored=f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any;
 const launch={...JSON.parse(stored.launch_json),workspace,timeout_seconds:1800,interactive:false};
 f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(JSON.stringify(launch),session);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,started);f.clearCache();
 const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence:{source:'aplexer_retirement',
  native_identity:{id:native,tag:'task-hub2-'+session,workspace},containment_empty:true,
  native_exit:{code:0,exited_at_ms:Date.now()},native_deadline:{deadline_ms:started+1800000,exceeded:false}}};
 if(complete){const response=await f.call('/api/sessions/'+session+'/finish','POST',finish);assert.equal(response.status,201,await response.clone().text());}
 return{epoch,native,finish};
}

test('qualified completed headless capture is retained-only and never requires a running session',async()=>{
 const f=fixture(),session='completed-retained-capture';await completedHeadless(f,session);
 const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
 const response=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'retained-once'},actor);
 assert.equal(response.status,201,await response.clone().text());
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'completed-awaiting-review');
});


const captureOperator={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
test('failed legacy screen capture releases the machine queue without changing send or stop fences',async()=>{
 const f=fixture(),first='poison-screen',next='starved-capture';
 await completedHeadless(f,first,undefined,false);await completedHeadless(f,next,'22222222-2222-4222-8222-222222222222',false);
 const {socket,frames}=captureSocket(f);
 const enqueue=async(session:string,key:string)=>(await (await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key,mode:'screen'},captureOperator)).json() as any).command;
 const poison=await enqueue(first,'poison');
 const waiting=await enqueue(next,'waiting');
 f.database.prepare('UPDATE session_commands SET created_at=? WHERE id=?').run(1,poison.id);
 frames.length=0;await (f.machine as any).sendPendingCommands(socket,'h1');
 assert.equal(frames[0].command.id,poison.id);
 assert.ok(frames.some(m=>m.command.id===waiting.id));
 const path='/api/sessions/'+first+'/commands/'+poison.id+'/ack';
 const receipt={epoch:poison.epoch,result:{error:'capture_outcome_uncertain',reason:'capture_outcome_uncertain'}};
 assert.equal((await f.call(path,'POST',receipt)).status,200);
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(poison.id) as any).state,'failed');
 assert.equal(frames.at(-1).command.id,waiting.id);
 assert.equal((await f.call(path,'POST',receipt)).status,200,'failed receipt replay is idempotent');
 assert.equal((await f.call(path,'POST',{...receipt,result:{error:'different'}})).status,409);
});

test('interrupted terminal capture accepts only exact failure binding and never reports output',async()=>{
 const f=fixture(),session='terminal-capture-interrupted';await completedHeadless(f,session);
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'interrupted'},captureOperator);
 const command=(await made.json() as any).command;
 const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
 const result={error:'capture_outcome_uncertain',reason:'capture_outcome_uncertain',capture_binding:command.capture_binding,capture_source:'unavailable'};
 assert.equal((await f.call(path,'POST',{epoch:command.epoch,result:{...result,output:'invented'}})).status,400);
 assert.equal((await f.call(path,'POST',{epoch:command.epoch,result:{...result,capture_binding:{...command.capture_binding,native_id:'foreign'}}})).status,409);
 assert.equal((await f.call(path,'POST',{epoch:command.epoch,result})).status,200);
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'failed');
});
function captureSocket(f:ReturnType<typeof fixture>){const frames:any[]=[];const socket={readyState:1,
 deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'capture-test'}),
 send:(raw:string)=>frames.push(JSON.parse(raw))};f.sockets.push(socket);return{socket,frames};}

test('completed retained capture dispatch and ACK bind exact op/native/digest and remain immutable',async()=>{
 const f=fixture(),session='retained-ack',meta=await completedHeadless(f,session),{frames}=captureSocket(f);
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'retained'},captureOperator);
 assert.equal(made.status,201);const wire=(await made.json() as any).command;
 assert.deepEqual(frames.at(-1).command,wire);
 assert.deepEqual(wire.capture_binding,{native_id:meta.native,operation_id:'op-'+session,
  request_digest:(f.database.prepare('SELECT request_digest FROM session_commands WHERE id=?').get(wire.id) as any).request_digest});
 const path='/api/sessions/'+session+'/commands/'+wire.id+'/ack';
 const body={epoch:meta.epoch,result:{output:'retained tool event',capture_binding:wire.capture_binding,capture_source:'retained_task_output'}};
 assert.equal((await f.call(path,'POST',body)).status,200);
 f.restart();assert.equal((await f.call(path,'POST',body)).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'completed-awaiting-review');
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(wire.id) as any).state,'acked');
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'retained'},captureOperator)).status,200);
});

test('headless capture queued running survives positive finish with the identical read-only envelope',async()=>{
 const f=fixture(),session='capture-finish-race',meta=await completedHeadless(f,session,undefined,false),{socket,frames}=captureSocket(f);
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'before-finish'},captureOperator);
 assert.equal(made.status,201);const before=frames.at(-1).command;
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',meta.finish)).status,201);
 await (f.machine as any).sendPendingCommands(socket,'h1');assert.deepEqual(frames.at(-1).command,before);
 const result={output:'retained after completion',capture_source:'retained_task_output',capture_binding:before.capture_binding};
 assert.equal((await f.call('/api/sessions/'+session+'/commands/'+before.id+'/ack','POST',{epoch:meta.epoch,result})).status,200);
});

test('terminal retained capture refuses screen, unqualified state/proof, and nonoperator authority',async()=>{
 const f=fixture(),session='capture-terminal-refusals';await completedHeadless(f,session);
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',mode:'screen',key:'screen'},captureOperator)).status,409);
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'spoof',capture_binding:{native_id:'foreign'}},captureOperator)).status,400);
 const agent={'x-hub2-actor':JSON.stringify({id:'agent',kind:'agent',resource_id:'project-test',scopes:['session:capture']})};
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'agent'},agent)).status,409);
 const original=f.database.prepare('SELECT * FROM sessions WHERE id=?').get(session) as any;
 for(const state of ['stopped','lost','failed']){
  f.database.prepare('UPDATE sessions SET state=? WHERE id=?').run(state,session);f.clearCache();
  assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:state},captureOperator)).status,409);
 }
 f.database.prepare("UPDATE sessions SET state='completed-awaiting-review',evidence_digest=NULL WHERE id=?").run(session);f.clearCache();
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'no-proof'},captureOperator)).status,409);
 f.database.prepare('UPDATE sessions SET evidence_digest=?,evidence_json=? WHERE id=?').run(original.evidence_digest,JSON.stringify({...JSON.parse(original.evidence_json),native_id:'foreign'}),session);f.clearCache();
 assert.equal((await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'foreign-proof'},captureOperator)).status,409);
});

test('terminal capture missing retained output is typed failed and repeats only its durable receipt',async()=>{
 const f=fixture(),session='capture-unavailable',meta=await completedHeadless(f,session);
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'missing'},captureOperator);const command=(await made.json() as any).command;
 const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
 const body={epoch:meta.epoch,result:{error:'task_output_unavailable',capture_source:'retained_task_output',capture_binding:command.capture_binding}};
 assert.equal((await f.call(path,'POST',body)).status,200);assert.equal((await f.call(path,'POST',body)).status,200);
 const row=f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(command.id) as any;
 assert.equal(row.state,'failed');assert.equal(JSON.parse(row.result_json).reason,'task_output_unavailable');
});

test('terminal ACK never accepts a foreign binding or an unqualified native pane; running legacy remains compatible',async()=>{
 const f=fixture(),session='retained-fences',meta=await completedHeadless(f,session,undefined,false);
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'running-legacy'},captureOperator);const command=(await made.json() as any).command;
 const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
 assert.equal((await f.call(path,'POST',{epoch:meta.epoch,result:{output:'legacy running'}})).status,200);
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',meta.finish)).status,201);
 assert.equal((await f.call(path,'POST',{epoch:meta.epoch,result:{output:'legacy running'}})).status,200,'old running ACK replay stays idempotent after finish');
 const terminal=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'new-terminal'},captureOperator);const c=(await terminal.json() as any).command;
 for(const result of [{output:'wrong'}, {output:'pane',capture_source:'native_pane',capture_binding:c.capture_binding},
  {output:'wrong digest',capture_source:'retained_task_output',capture_binding:{...c.capture_binding,request_digest:'0'.repeat(64)}}]){
  const ack=await f.call('/api/sessions/'+session+'/commands/'+c.id+'/ack','POST',{epoch:meta.epoch,result});
  assert([400,409].includes(ack.status));
 }
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(c.id) as any).state,'pending');
});

test('real Python retained file ACK composes with qualified completed Machine capture without native calls',async()=>{
 const {spawnSync}=await import('node:child_process'),{mkdirSync,mkdtempSync,rmSync}=await import('node:fs'),{resolve,join}=await import('node:path');
 const base=resolve(import.meta.dirname,'../../.local/tmp');mkdirSync(base,{recursive:true});const directory=mkdtempSync(join(base,'terminal-capture-wire-'));
 const f=fixture(),session='terminal-wire-composition';
 try{
  const meta=await completedHeadless(f,session,undefined,true,directory);
  const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'composed'},captureOperator);assert.equal(made.status,201);
  const wire=(await made.json() as any).command;
  const script=`import json,sys,time
from pathlib import Path
from agent_hub_host.agent import Bridge,Journal
from agent_hub_host import task_output
command=json.loads(sys.stdin.read());root=Path(sys.argv[1]);journal=Journal(root/'private/journal.sqlite')
binding=command['capture_binding'];tag='task-hub2-'+command['session_id'];task='hub2-'+command['session_id']
journal.db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive) VALUES(?,?,?,?,?,?,?,'exited',0)",(binding['operation_id'],command['session_id'],command['epoch'],'immutable-launch',str(root),tag,binding['native_id']));journal.db.commit()
spec={'workspace':str(root),'operation_id':binding['operation_id'],'epoch':command['epoch']}
output=task_output.prepare_output(task,spec,'local-go','opencode','synthetic private prompt');outdir=root.joinpath(*output['parts']);created=int(time.time()*1000)-1000
record={'session_id':binding['native_id'],'workspace':str(root),'tag':tag,'created_at_ms':created,'task_output':output}
start={'schema_version':1,'parent_session':{'id':binding['native_id'],'workspace':str(root),'tag':tag},'cwd':str(root),'output_dir':str(outdir),'started_ms':created+1,'profile':'local-go','engine':'opencode','prompt_sha256':output['prompt_sha256']}
for path,value in ((root/'.local'/('launch-'+task+'.json'),record),(outdir/'START.json',start)):
 path.write_text(json.dumps(value));path.chmod(0o600)
text=json.dumps({'type':'tool_use','part':{'type':'tool','tool':'shell','state':{'status':'completed','output':'CANARY-OK:synthetic-retained'}}})
(outdir/'stdout.log').write_text(text);(outdir/'stdout.log').chmod(0o664)
def forbidden(*args,**kw):raise AssertionError('terminal capture must not invoke any native command')
bridge=Bridge(None,journal,[root],['go'],executable=sys.executable,runner=forbidden,machine_id='h1')
result=bridge.command(command);assert result['capture_source']=='retained_task_output' and result['output']==text
journal.db.close();journal=Journal(root/'private/journal.sqlite');bridge.journal=journal;bridge.launcher.journal=journal
assert bridge.command(command)==result
payload=json.loads(journal.db.execute('SELECT payload FROM outbox').fetchone()[0]);journal.db.close();print(json.dumps(payload))
`;
  const child=spawnSync('python3',['-c',script,directory],{input:JSON.stringify(wire),encoding:'utf8',timeout:120_000,maxBuffer:16384,
   env:{...process.env,PYTHONPATH:resolve(import.meta.dirname,'../host')}});
  assert.equal(child.status,0,child.stderr);const body=JSON.parse(child.stdout);
  assert.equal((await f.call('/api/sessions/'+session+'/commands/'+wire.id+'/ack','POST',body)).status,200);
  const result=JSON.parse((f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get(wire.id) as any).result_json);
  assert.equal(JSON.parse(result.output).part.state.status,'completed');assert.equal(result.capture_source,'retained_task_output');
  assert(!JSON.stringify(result).includes('synthetic private prompt'));
 }finally{f.database.close();rmSync(directory,{recursive:true});}
});

test('managed Claude opt-in needs current socket heartbeat, not stale persisted capabilities',async()=>{
 const f=fixture(),frames:any[]=[];
 const cap='managed:hub-claude:opus:medium:v1';
 const makeSocket=(id:string)=>{
  let attachment:any={machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:Date.now(),connection_id:id};
  return{readyState:1,deserializeAttachment:()=>attachment,serializeAttachment:(next:any)=>{attachment=next;},
   send:(raw:string)=>frames.push(JSON.parse(raw)),close(){this.readyState=3;}};
 };
 const survivingOld=makeSocket('surviving-old');f.sockets.push(survivingOld);
 const beat=()=>f.call('/api/heartbeat','POST',{labels:[],engines:['claude'],capabilities:['headless',cap]});
 assert.equal((await beat()).status,200);
 const reservation=(id:string,extra:any={})=>f.call('/_internal/reserve','POST',{
  operation_id:'op-'+id,dispatch_id:'dispatch-'+id,attempt:0,session_id:id,project_id:'project-test',
  intake_id:'intake-'+id,machine_id:'h1',request_digest:'digest-'+id,title:'managed proof',
  acceptance_criteria:['proof'],account_id:'claude',launch:{workspace:'/tmp',engine:'claude',model:'opus',
   effort:'medium',prompt:'do real work',interactive:false,managed_credential_label:'hub-claude',...extra}});
 // A new daemon's HTTP heartbeat must never bless the surviving old socket.
 assert.equal((await reservation('pre-handshake')).status,409);
 assert.notEqual(survivingOld.deserializeAttachment().managed_claude_ready,true);
 const first=makeSocket('managed-first');f.sockets.splice(0,1,first);
 const frame={type:'managed.claude.ready',protocol:'hub2-managed-claude-exec-v1',ready:true};
 await f.machine.webSocketMessage(survivingOld as any,JSON.stringify(frame));
 assert.equal((await reservation('stale-socket-frame')).status,409);
 await f.machine.webSocketMessage(first as any,JSON.stringify({...frame,ready:'true'}));
 assert.equal((await reservation('malformed-frame')).status,409);
 await f.machine.webSocketMessage(first as any,JSON.stringify(frame));frames.length=0;
 const accepted=await reservation('managed-one');assert.equal(accepted.status,201);
 const epoch=(await accepted.json() as any).epoch;
 assert.equal((await f.call('/_internal/activate','POST',{operation_id:'op-managed-one',session_id:'managed-one',epoch})).status,201);
 assert.equal(frames.filter(frame=>frame.type==='session.offer').length,1);
 const poll=await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})});
 assert.deepEqual((await poll.json() as any).offers,[],'old REST pollers cannot receive the new selector');
 // Rollback/reconnect has no capability observation even though DB still has it.
 f.sockets.splice(0);const old=makeSocket('old-host');f.sockets.push(old);frames.length=0;
 const oldRouting=await (await f.call('/_internal/routing')).json() as any;
 assert(!oldRouting.capabilities.includes(cap));
 assert.equal((await reservation('managed-two')).status,409);
 await (f.machine as any).sendOffers(old,'h1');assert.equal(frames.length,0);
 await f.machine.webSocketMessage(old as any,JSON.stringify({type:'offer_ack',session_id:'managed-one',epoch}));
 assert.equal(frames.at(-1).error,'managed_exec_unavailable');
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('managed-one') as any).state,'offered');
 // Source upgrade + scoped repin are observed by ordinary heartbeat, no restart.
 assert.equal((await beat()).status,200);
 assert.equal((await reservation('managed-two')).status,409,'HTTP alone cannot enable this socket');
 await f.machine.webSocketMessage(old as any,JSON.stringify(frame));
 assert.equal((await reservation('managed-two')).status,201);
 frames.length=0;await (f.machine as any).sendOffers(old,'h1');
 assert(frames.some(frame=>frame.offer.launch.managed_credential_label==='hub-claude'));
 assert.equal((await reservation('bad-model',{model:'sonnet'})).status,400);
 assert.equal((await reservation('bad-mode',{interactive:true})).status,400);
 assert.equal((await reservation('bad-label',{managed_credential_label:'other'})).status,400);
 // Withdrawal is also a normal heartbeat and immediately stops opt-in dispatch.
 await f.call('/api/heartbeat','POST',{labels:[],engines:['claude'],capabilities:['headless']});
 assert.equal((await reservation('managed-three')).status,409);
 // More than one whole offer page may remain pending across a rollback.
 await beat();await f.machine.webSocketMessage(old as any,JSON.stringify(frame));
 for(let i=0;i<10;i++){
  const id='held-'+i,r=await reservation(id);assert.equal(r.status,201);
  const value=await r.json() as any;
  assert.equal((await f.call('/_internal/activate','POST',{operation_id:'op-'+id,session_id:id,epoch:value.epoch})).status,201);
 }
 f.sockets.splice(0);const legacy=makeSocket('legacy-after-rollback');f.sockets.push(legacy);frames.length=0;
 const normal=await f.call('/_internal/reserve','POST',{operation_id:'op-normal',dispatch_id:'dispatch-normal',attempt:0,
  session_id:'ordinary-after-managed',project_id:'project-test',intake_id:'ordinary-intake',machine_id:'h1',request_digest:'c'.repeat(64),
  title:'ordinary start',acceptance_criteria:['proof'],account_id:'codex',launch:{workspace:'/tmp',engine:'codex',model:'gpt-6.1-sol',
   prompt:'normal work',interactive:false}});
 assert.equal(normal.status,201);const normalEpoch=(await normal.json() as any).epoch;
 assert.equal((await f.call('/_internal/activate','POST',{operation_id:'op-normal',session_id:'ordinary-after-managed',epoch:normalEpoch})).status,201);
 await (f.machine as any).sendOffers(legacy,'h1');
 assert(frames.some(value=>value.type==='session.offer'&&value.offer.session_id==='ordinary-after-managed'));
 assert(!frames.some(value=>value.type==='session.offer'&&value.offer.launch.managed_credential_label));
 const ordinaryPoll=await f.call('/api/offers','GET',undefined,{'x-hub2-actor':JSON.stringify({...machineActor,scopes:['machine:offer']})});
 assert.deepEqual((await ordinaryPoll.json() as any).offers.map((offer:any)=>offer.session_id),['ordinary-after-managed']);
 f.database.close();
});

test('64KiB retained capture survives HTTP escaping, exact replay and targeted receipt lookup',async()=>{
 const f=fixture(),session='capture-64k',meta=await completedHeadless(f,session);
 for(const [index,output] of ['x'.repeat(65536),'\0'.repeat(65536),'😀'.repeat(16384)].entries()){
  const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'large-'+index},captureOperator);
  const command=(await made.json() as any).command;
  const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
  const body={epoch:meta.epoch,result:{output,capture_binding:command.capture_binding,capture_source:'retained_task_output'}};
  const frozen=JSON.stringify(body);
  const replay=()=>f.machine.fetch(new Request('https://machine.test'+path,{method:'POST',headers:header,body:frozen}));
  assert.equal((await replay()).status,200,'first delivery of a previously unaccepted large frozen ACK');
  const accepted=f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get(command.id) as any;
  f.restart();const duplicate=await replay();assert.equal(duplicate.status,200);
  assert.equal((await duplicate.json() as any).duplicate,true,'lost-200 receipt retries exactly after restart');
  assert.equal((f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get(command.id) as any).result_json,accepted.result_json);
  assert.equal((await f.call(path,'POST',{...body,result:{...body.result,output:output.slice(1)}})).status,409);
  const read=await f.call('/api/sessions/'+session+'/commands?command_id='+command.id,'GET',undefined,captureOperator);
  const data=await read.json() as any;assert.equal(data.commands.length,1);
  assert.equal(data.commands[0].ack.capture,output);assert.equal(data.commands[0].ack.output,output);
 }
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'over-limit'},captureOperator);
 const command=(await made.json() as any).command;
 const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
 assert.equal((await f.call(path,'POST',{epoch:meta.epoch,result:{output:'x'.repeat(65537),capture_binding:command.capture_binding,capture_source:'retained_task_output'}})).status,400);
 assert.equal((await f.call(path,'POST',{epoch:meta.epoch,result:{output:'small',padding:'x'.repeat(401*1024)}})).status,413);
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'pending');
});

test('capture allowance never enlarges persisted SEND or STOP ACK budgets',async()=>{
 const f=fixture(),session='noncapture-bounds',meta=await completedHeadless(f,session);
 for(const kind of ['send','stop']){
  const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:kind+'-limits'},captureOperator);
  const command=(await made.json() as any).command;
  f.database.prepare('UPDATE session_commands SET kind=? WHERE id=?').run(kind,command.id);
  const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
  for(const output of ['x'.repeat(9000),'\0'.repeat(65536)]){
   assert.equal((await f.call(path,'POST',{epoch:meta.epoch,result:{output}})).status,413,kind+' old result/body budget');
  }
  assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'pending');
 }
});

test('large legacy running screen capture uses same byte budget without retained metadata',async()=>{
 const f=fixture(),session='legacy-capture-64k',epoch=await startClaimed(f,session,'11111111-1111-4111-8111-111111111111');
 const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'screen',mode:'screen'},captureOperator);
 const command=(await made.json() as any).command;assert.equal(command.capture_binding,undefined);
 const path='/api/sessions/'+session+'/commands/'+command.id+'/ack';
 assert.equal((await f.call(path,'POST',{epoch,result:{output:'x'.repeat(65536)}})).status,200);
});

test('oversized unfiltered history refuses explicitly while selected receipts stay complete and scoped',async()=>{
 const f=fixture(),session='large-history',meta=await completedHeadless(f,session);let target='';
 for(let index=0;index<12;index++){
  const made=await f.call('/api/sessions/'+session+'/commands','POST',{kind:'capture',key:'history-'+index},captureOperator);
  const command=(await made.json() as any).command;target=command.id;
  assert.equal((await f.call('/api/sessions/'+session+'/commands/'+target+'/ack','POST',{
   epoch:meta.epoch,result:{output:'\0'.repeat(65536),capture_binding:command.capture_binding,capture_source:'retained_task_output'}})).status,200);
 }
 const history=await f.call('/api/sessions/'+session+'/commands','GET',undefined,captureOperator);
 assert.equal(history.status,413);assert.equal((await history.json() as any).error,'command_history_too_large');
 const exact=await (await f.call('/api/sessions/'+session+'/commands?command_id='+target,'GET',undefined,captureOperator)).json() as any;
 assert.equal(exact.commands.length,1);assert.equal(exact.commands[0].ack.capture.length,65536);
 for(const query of ['command_id=bad%2Fid','command_id=','command_id='+target+'&command_id='+target]){
  assert.equal((await f.call('/api/sessions/'+session+'/commands?'+query,'GET',undefined,captureOperator)).status,400);
 }
 const unknown=await (await f.call('/api/sessions/'+session+'/commands?command_id=missing','GET',undefined,captureOperator)).json() as any;
 assert.deepEqual(unknown,{commands:[],next_cursor:null});
 await completedHeadless(f,'other-history','99999999-2222-4333-8444-555555555555');
 const foreign=await (await f.call('/api/sessions/other-history/commands?command_id='+target,'GET',undefined,captureOperator)).json() as any;
 assert.deepEqual(foreign,{commands:[],next_cursor:null});
 const denied={'x-hub2-actor':JSON.stringify({id:'agent',kind:'agent',resource_id:'foreign',scopes:['session:read']})};
 assert.equal((await f.call('/api/sessions/'+session+'/commands?command_id='+target,'GET',undefined,denied)).status,404);
});


const failedStopActor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
async function failedPrelaunchFixture(label:string){
 const f=fixture(),epoch=await startClaimed(f,label,null),frames:any[]=[];
 f.database.prepare("UPDATE sessions SET state='failed' WHERE id=?").run(label);
 f.database.prepare("UPDATE machine_session_operations SET state='failed' WHERE session_id=?").run(label);f.clearCache();
 f.sockets.push({readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:(v:string)=>frames.push(JSON.parse(v))});
 return {f,epoch,frames,base:'/api/sessions/'+label+'/commands'};
}

test('failed prelaunch stop waits for exact host dispatch fence and replays without fabricating native exit',async()=>{
 const {f,epoch,frames,base}=await failedPrelaunchFixture('failed-fenced-stop');
 const queued=await f.call(base,'POST',{kind:'stop',key:'owned-stop'},failedStopActor);assert.equal(queued.status,201);
 const {command}=await queued.json() as any;
 assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'pending');
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('failed-fenced-stop') as any).state,'failed');
 assert.equal(frames.at(-1).command.id,command.id);assert.equal(frames.at(-1).command.pre_native,true);
 const beforeEvents=f.events.length;f.restart();
 const repeated=await f.call(base,'POST',{kind:'stop',key:'owned-stop'},failedStopActor);assert.equal((await repeated.json() as any).command.id,command.id);
 const body={epoch,result:{stopped:true,evidence:'dispatch_fenced'}};
 assert.equal((await f.call(base+'/'+command.id+'/ack','POST',body)).status,200);
 assert.deepEqual({...f.database.prepare('SELECT state,native_id FROM sessions WHERE id=?').get('failed-fenced-stop') as any},{state:'stopped',native_id:null});
 const stopEvents=f.events.slice(beforeEvents).filter(e=>e.body.reason==='stop_confirmed');assert.equal(stopEvents.length,1);
 assert.equal(stopEvents[0].body.no_dispatch,true);assert.equal(stopEvents[0].body.native_id,null);
 assert.equal(stopEvents[0].body.native_exit_confirmed,undefined);
 assert.deepEqual(await (await f.call(base+'/'+command.id+'/ack','POST',body)).json(),{acknowledged:true,duplicate:true});
 assert.equal(f.events.slice(beforeEvents).filter(e=>e.body.reason==='stop_confirmed').length,1);
});

test('failed prelaunch stop refuses missing proof and native-exit substitution without changing historical failure',async()=>{
 for(const [i,result] of [{stopped:true},{stopped:true,evidence:'native_exit',native_id:'invented-native'},{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'}].entries()){
  const {f,epoch,base}=await failedPrelaunchFixture('failed-unconfirmed-'+i);
  const response=await f.call(base,'POST',{kind:'stop',key:'owned-stop'},failedStopActor);assert.equal(response.status,201);
  const {command}=await response.json() as any;
  assert.equal((await f.call(base+'/'+command.id+'/ack','POST',{epoch,result})).status,200);
  const row=f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(command.id) as any;
  assert.equal(row.state,'failed');assert.equal(JSON.parse(row.result_json).error,'stop_unconfirmed');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('failed-unconfirmed-'+i) as any).state,'failed');
  assert.equal(f.events.filter(e=>e.body.reason==='stop_confirmed').length,0);
 }
});

test('failed prelaunch stop fences foreign actors stale epoch and native race',async()=>{
 for(const mode of ['foreign','epoch','successor','native']){
  const {f,epoch,base}=await failedPrelaunchFixture('failed-fence-'+mode);
  const response=await f.call(base,'POST',{kind:'stop',key:'owned-stop'},failedStopActor);assert.equal(response.status,201);
  const {command}=await response.json() as any;
  if(mode==='native')f.database.prepare('UPDATE sessions SET native_id=? WHERE id=?').run('actual-native','failed-fence-'+mode);
  if(mode==='successor')f.database.prepare('UPDATE sessions SET epoch=epoch+1 WHERE id=?').run('failed-fence-'+mode);
  f.clearCache();
  const headers=mode==='foreign'?{'x-hub2-actor':JSON.stringify({...machineActor,resource_id:'foreign'})}:{};
  const ack=await f.call(base+'/'+command.id+'/ack','POST',{epoch:mode==='epoch'?epoch+1:epoch,result:{stopped:true,evidence:'dispatch_fenced'}},headers);
  assert([200,409].includes(ack.status));
  assert.notEqual((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(command.id) as any).state,'acked');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get('failed-fence-'+mode) as any).state,'failed');
 }
});

test('failed prelaunch stop does not authorize send capture foreign owner or failed native sessions',async()=>{
 const {f,base}=await failedPrelaunchFixture('failed-not-running');
 for(const kind of ['send','capture'])assert.equal((await f.call(base,'POST',{kind,key:'key-'+kind,...(kind==='send'?{text:'no'}:{})},failedStopActor)).status,409);
 const foreign={'x-hub2-actor':JSON.stringify({id:'other',kind:'operator',resource_id:'other',scopes:['session:stop']})};
 assert.equal((await f.call(base,'POST',{kind:'stop',key:'foreign'},foreign)).status,403);
 f.database.prepare('UPDATE sessions SET native_id=? WHERE id=?').run('native-existing','failed-not-running');f.clearCache();
 assert.equal((await f.call(base,'POST',{kind:'stop',key:'native-stop'},failedStopActor)).status,409);
});

test('finishWithoutDispatch surfaces attention and events on sessions show and events',async()=>{
 const f=fixture(),session='no-dispatch-events',epoch=await startClaimed(f,session,null);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());
 f.clearCache();
 const reply=await f.call('/api/sessions/'+session+'/finish','POST',{
  operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,
  failure_reason:'native_launch_route_missing',detail:'RuntimeError: native_launch_route_missing'});
 assert.equal(reply.status,200);
 const admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const shown=await f.call('/api/sessions/'+session,'GET',undefined,admin);
 assert.equal(shown.status,200);
 const view=(await shown.json() as any).session;
 assert.equal(view.attention?.reason,'native_launch_route_missing');
 assert.equal(view.attention?.detail,'Native launch route is unavailable.');
 const eventsRes=await f.call('/api/sessions/'+session+'/events','GET',undefined,admin);
 assert.equal(eventsRes.status,200);
 const eventsBody=(await eventsRes.json() as any);
 assert.ok(eventsBody.events.some((e:any)=>e.kind==='attention'&&e.reason==='native_launch_route_missing'));
});

// Missing status is an observation failure, not authority to retire the bound native.
test('unconfirmed custody survives missing null foreign and partial native observations',async()=>{
 for(const observed of ['native-original',null,'native-foreign','omitted']){
  const f=fixture(),session='custody-'+String(observed),epoch=await startClaimed(f,session,'native-original');
  const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
  const queued=await f.call(`/api/sessions/${session}/commands`,'POST',{key:'first-stop',kind:'stop'},actor);
  const {command}=await queued.json() as any;
  assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:observed==='omitted'?[]:[{
   session_id:session,native_id:observed,phase:'missing',last_activity_at:null,exit_code:null,containment_empty:false,
  }]})).status,200);
  assert.equal((await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',{epoch,result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'}})).status,200);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0);
  const reap=await (await f.call('/_internal/reap','POST',{dry_run:false})).json() as any;
  assert.equal(reap.reaped,0);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  const later=await f.call(`/api/sessions/${session}/commands`,'POST',{key:'qualified-stop',kind:'stop'},actor);
  assert.equal(later.status,201);
  const next=(await later.json() as any).command;
  assert.equal((await f.call(`/api/sessions/${session}/commands/${next.id}/ack`,'POST',{epoch:epoch+1,result:{stopped:true,evidence:'native_exit',native_id:'native-original'}})).status,409);
  assert.equal((await f.call(`/api/sessions/${session}/commands/${next.id}/ack`,'POST',{epoch,result:{stopped:true,evidence:'native_exit',native_id:'native-foreign'}})).status,200);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  assert.equal((f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(next.id) as any).state,'failed');
  const final=(await (await f.call(`/api/sessions/${session}/commands`,'POST',{key:'final-qualified-stop',kind:'stop'},actor)).json() as any).command;
  assert(final);
  const proof={epoch,result:{stopped:true,evidence:'native_exit',native_id:'native-original'}};
  assert.equal((await f.call(`/api/sessions/${session}/commands/${final.id}/ack`,'POST',proof)).status,200);
  assert.equal((await f.call(`/api/sessions/${session}/commands/${final.id}/ack`,'POST',proof)).status,200);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'stopped');
  assert.equal(f.events.filter(e=>e.path==='/_internal/stopped').length,1);
 }
});


test('native control diagnostics retain closed failures without qualifying stop or changing old ACKs',async()=>{
 for(const kind of ['stop','capture']){
  const f=fixture(),session='native-diagnostic-'+kind,native='11111111-2222-4333-8444-555555555555';
  try{
   const epoch=await startClaimed(f,session,native);
   const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
   const response=await f.call(`/api/sessions/${session}/commands`,'POST',{kind,key:'diagnostic-'+kind},actor);
   assert.equal(response.status,201);const command=(await response.json() as any).command;
   const diagnostic={native_control_stage:kind==='stop'?'stop_verify':'capture_retained',native_control_error:'timeout'};
   const result=kind==='stop'?{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop',...diagnostic}
     :{error:'task_output_unavailable',reason:'task_output_unavailable',...diagnostic};
   const ack=await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',{epoch,result});
   assert.equal(ack.status,200);
   const row=f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(command.id) as any;
   assert.equal(row.state,'failed');const stored=JSON.parse(row.result_json);
   assert.equal(stored.native_control_stage,diagnostic.native_control_stage);
   assert.equal(stored.native_control_error,'timeout');
   const listing=await (await f.call(`/api/sessions/${session}/commands`,'GET',undefined,actor)).json() as any;
   const listed=listing.commands.find((item:any)=>item.id===command.id);
   assert.equal(listed.ack.native_control_stage,diagnostic.native_control_stage);
   assert.equal(listed.ack.native_control_error,'timeout');
   if(kind==='stop')assert.equal(listed.ack.confirmed_exit,false);
   assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
   const duplicate=await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',{epoch,result});
   assert.equal(duplicate.status,200);
  }finally{f.database.close();}
 }
});

test('native control diagnostics strip arbitrary fields and preserve old missing metadata',async()=>{
 for(const extra of [{},{native_control_stage:'PRIVATE_PATH',native_control_error:'PRIVATE_TOKEN'},
                     {native_control_stage:'stop_verify',native_control_error:true}]){
  const f=fixture(),session='native-private-diagnostic',native='11111111-2222-4333-8444-555555555555';
  try{
   const epoch=await startClaimed(f,session,native);
   const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
   const response=await f.call(`/api/sessions/${session}/commands`,'POST',{kind:'stop',key:'private-diagnostic'},actor);
   const command=(await response.json() as any).command;
   assert.equal((await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',{
    epoch,result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop',...extra}})).status,200);
   const stored=JSON.parse((f.database.prepare('SELECT result_json FROM session_commands WHERE id=?').get(command.id) as any).result_json);
   assert.equal(JSON.stringify(stored).includes('PRIVATE'),false);
   if(Object.keys(extra).length){assert.equal(stored.native_control_stage,'unknown');assert.equal(stored.native_control_error,'unknown');}
   else assert.deepEqual(stored,{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'});
  }finally{f.database.close();}
 }
});

test('native control diagnostics never alter successful qualified control wire',async()=>{
 for(const kind of ['capture','stop']){
  const f=fixture(),session='native-healthy-'+kind,native='11111111-2222-4333-8444-555555555555';
  try{
   const epoch=await startClaimed(f,session,native);
   const actor={'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})};
   const response=await f.call(`/api/sessions/${session}/commands`,'POST',{kind,key:'healthy-'+kind},actor);
   const command=(await response.json() as any).command;
   const result=kind==='stop'?{stopped:true,evidence:'native_exit',native_id:native}:{output:'synthetic returned output'};
   assert.equal((await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',{
    epoch,result:{...result,native_control_stage:kind==='stop'?'stop_verify':'capture_rpc',native_control_error:'timeout'}})).status,200);
   const row=f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(command.id) as any;
   assert.equal(row.state,'acked');const stored=JSON.parse(row.result_json);
   assert.equal('native_control_stage' in stored,false);assert.equal('native_control_error' in stored,false);
   for(const [key,value] of Object.entries(result))assert.deepEqual(stored[key],value);
  }finally{f.database.close();}
 }
});


test('launch privacy closes receipt reason and detail before actual public persistence',async()=>{
 const admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 for(const [i,reason] of ['opaque_secret','/PRIVATE/path prompt','workspace_unavailable','headless_effort_unsupported'].entries()){
  const f=fixture(),session='privacy-receipt-'+i;
  try{
   const epoch=await startClaimed(f,session,null);
   f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());f.clearCache();
   const response=await f.call('/api/sessions/'+session+'/finish','POST',{
    operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,
    failure_reason:reason,detail:'PRIVATE /secret/path prompt and opaque_secret'});
   assert.equal(response.status,200);
   const expected=['workspace_unavailable','headless_effort_unsupported'].includes(reason)?reason:'native_dispatch_not_started';
   const stored=f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session) as any;
   assert.equal(stored.reason,expected);
   const view=await (await f.call('/api/sessions/'+session,'GET',undefined,admin)).json() as any;
   const events=await (await f.call('/api/sessions/'+session+'/events','GET',undefined,admin)).json() as any;
   assert.equal(view.session.attention.reason,expected);
   const publicText=JSON.stringify({view,events,forwarded:f.events});
   for(const value of ['PRIVATE','/secret/path','opaque_secret','prompt and'])assert.equal(publicText.includes(value),false);
   assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'failed');
   assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{
    operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,
    failure_reason:reason,detail:'PRIVATE'})).status,200);
  }finally{f.database.close();}
 }
});

test('launch privacy projects historical stored diagnostics without changing rows',async()=>{
 const f=fixture(),session='privacy-legacy',admin={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 try{
  const epoch=await startClaimed(f,session,null);
  f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,Date.now());f.clearCache();
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{
   operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true})).status,200);
  const row=f.database.prepare('SELECT attempt FROM sessions WHERE id=?').get(session) as any;
  f.database.prepare('UPDATE attention SET reason=? WHERE session_id=?').run('opaque_secret',session);
  f.database.prepare('UPDATE sessions SET evidence_json=? WHERE id=?').run(JSON.stringify({_hub_host_start_diagnostic:{
   operation_id:'op-'+session,attempt:row.attempt,epoch,reason:'opaque_secret',stage:'host_launch',detail:'PRIVATE /secret/path prompt'}}),session);
  f.database.prepare('UPDATE machine_outbox SET payload_json=? WHERE operation_id=?').run(JSON.stringify({
   session_id:session,reason:'opaque_secret',failure_reason:'opaque_secret',detail:'PRIVATE /secret/path prompt'}),'op-'+session);
  f.clearCache();
  const before=JSON.stringify(f.database.prepare('SELECT evidence_json FROM sessions WHERE id=?').get(session));
  const view=await (await f.call('/api/sessions/'+session,'GET',undefined,admin)).json();
  const events=await (await f.call('/api/sessions/'+session+'/events','GET',undefined,admin)).json();
  for(const value of ['PRIVATE','/secret/path','opaque_secret'])assert.equal(JSON.stringify({view,events}).includes(value),false);
  assert.equal(JSON.stringify(f.database.prepare('SELECT evidence_json FROM sessions WHERE id=?').get(session)),before);
 }finally{f.database.close();}
});

test('launch privacy closes authenticated host attention while retaining known fallback',async()=>{
 for(const reason of ['opaque_secret','workspace_label_unavailable','provider_auth_failed']){
  const f=fixture(),session='privacy-attention';
  try{
   await startOffered(f,session);
   const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'socket'}),send:()=>{}};
   f.sockets.push(socket);
   await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'host.error',session_id:session,
    operation_id:'op-'+session,stage:'host_launch',reason,detail:'PRIVATE /secret/path prompt'}));
   const stored=f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session) as any;
   assert.equal(stored.reason,reason==='opaque_secret'?'host_operation_failed':reason);
   assert.equal(JSON.stringify(f.events).includes('PRIVATE'),false);
   assert.equal(JSON.stringify(f.events).includes('opaque_secret'),false);
   assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,
                reason==='provider_auth_failed'?'expired':'failed');
  }finally{f.database.close();}
 }
});

test('missing native after startup grace retains custody and requests qualified STOP',async()=>{
 const f=fixture(),session='missing-after-start-grace';await startClaimed(f,session,'native-absent');
 f.database.prepare('UPDATE sessions SET created_at=? WHERE id=?').run(Date.now()-CLAIMED_WITHOUT_NATIVE_GRACE_MS-1000,session);
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:session,native_id:'native-absent',phase:'missing',last_activity_at:null,exit_code:null,containment_empty:false,
 }]})).status,200);
 const reap=await (await f.call('/_internal/reap','POST',{dry_run:false})).json() as any;
 assert.equal(reap.reaped,0);assert.equal(reap.stop_requested,1);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
 assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0);
 assert.equal(f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session),undefined);
 const again=await (await f.call('/_internal/reap','POST',{dry_run:false})).json() as any;
 assert.equal(again.reaped,0);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
 const command=f.database.prepare("SELECT id,epoch FROM session_commands WHERE session_id=? AND kind='stop' AND state='pending'").get(session) as any;
 assert(command);
 const proof={epoch:command.epoch,result:{stopped:true,evidence:'native_exit',native_id:'native-absent'}};
 assert.equal((await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',proof)).status,200);
 assert.equal((await f.call(`/api/sessions/${session}/commands/${command.id}/ack`,'POST',proof)).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'stopped');
 assert.equal(f.events.filter(e=>e.path==='/_internal/stopped').length,1);
});


test('recurring heartbeats cannot postpone the pending reaper alarm or hide an absent native',async(t)=>{
 let now=Date.now();t.mock.method(Date,'now',()=>now);
 const f=fixture(),session='heartbeat-reaper-bound',native='11111111-2222-4333-8444-555555555555';
 const epoch=await startClaimed(f,session,native),revokedBefore=f.revocations.length;
 const old=now-CLAIMED_WITHOUT_NATIVE_GRACE_MS-1000;
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(old,old,session);
 const due=f.alarm;assert.equal(typeof due,'number');assert(Number(due)<=now+180_000);
 while(now+15_000<Number(due)){
  now+=15_000;
  f.database.prepare('INSERT OR REPLACE INTO native_inventory_meta VALUES(1,?)').run(JSON.stringify({
   snapshot_id:'fixture',started_at_ms:now-1,observed_at_ms:now,
  }));f.clearCache();
  assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})).status,200);
  assert.equal(f.alarm,due,'a heartbeat must not push the scheduled reaper into the future');
 }
 now=Number(due)+1;
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})).status,200);
 assert.equal(f.alarm,due,'an overdue alarm also survives a heartbeat racing the poller');
 await f.machine.alarm();
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
 assert.equal(f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session),undefined);
 assert.equal(f.events.filter(e=>['/_internal/reaped','/_internal/stopped'].includes(e.path)).length,0,
              'an overdue alarm is not physical-exit or capacity-release proof');
 assert.equal(f.revocations.length,revokedBefore);
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 const path='/api/sessions/'+session+'/commands';
 const first=(await (await f.call(path,'POST',{kind:'stop',key:'heartbeat-unconfirmed'},actor)).json() as any).command;
 assert(first);
 assert.equal((await f.call(path+'/'+first.id+'/ack','POST',{epoch,result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'}})).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
 assert.equal(f.events.filter(e=>['/_internal/reaped','/_internal/stopped'].includes(e.path)).length,0);
 assert.equal(f.revocations.length,revokedBefore);
 const final=(await (await f.call(path,'POST',{kind:'stop',key:'heartbeat-qualified'},actor)).json() as any).command;
 assert(final);
 const proof={epoch,result:{stopped:true,evidence:'native_exit',native_id:native}};
 assert.equal((await f.call(path+'/'+final.id+'/ack','POST',proof)).status,200);
 assert.equal((await f.call(path+'/'+final.id+'/ack','POST',proof)).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'stopped');
 assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0);
 assert.equal(f.events.filter(e=>e.path==='/_internal/stopped').length,1);
 f.database.close();
});

test('qualified native exits tolerate bounded host clock skew without relaxing the deadline fence',async()=>{
 for(const skew of [300,5000,5001]){
  const f=fixture(),session='exit-clock-'+skew,native='native-clock',epoch=await startClaimed(f,session,native),admitted=Date.now();
  const launch=JSON.parse((f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(session) as any).launch_json);
  launch.timeout_seconds=1800;f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(JSON.stringify(launch),session);
  f.database.prepare('INSERT OR REPLACE INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,admitted);
  const response=await f.call('/api/sessions/'+session+'/finish','POST',{operation_id:'op-'+session,epoch,native_id:native,exit_code:127,native_exit_confirmed:true,evidence:{
   source:'aplexer_retirement',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
   native_exit:{code:127,signal:null,exited_at_ms:admitted-skew},native_deadline:{deadline_ms:admitted+1800_000,exceeded:false},
  }});
  assert.equal(response.status,skew<=5000?201:409,await response.clone().text());
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,skew<=5000?'failed':'running');
 }
});


test('complete census omission retains custody in all six modes until qualified STOP',async()=>{
 for(const mode of ['complete','incomplete','stale','present','new-start','predates-start']){
  const f=fixture(),session='census-omitted-'+mode,native='11111111-2222-4333-8444-555555555555';
  const epoch=await startClaimed(f,session,native);
  const old=Date.now()-CLAIMED_WITHOUT_NATIVE_GRACE_MS-1000;
  f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(old,mode==='new-start'?Date.now():old,session);
  const observed=mode==='stale'?Date.now()-100_000:Date.now();
  const started=mode==='predates-start'?old-1:observed-1;
  if(mode!=='incomplete')f.database.prepare('INSERT INTO native_inventory_meta VALUES(1,?)').run(JSON.stringify({snapshot_id:'fixture',started_at_ms:started,observed_at_ms:observed}));
  if(mode==='present')f.database.prepare('INSERT INTO native_inventory_rows VALUES(?,?)').run(native,'{}');
  const revokedBefore=f.revocations.length;
  const result=await (await f.call('/_internal/reap','POST',{dry_run:false})).json() as any;
  assert.equal(result.reaped,0);
  assert.equal(result.stop_requested,0,'omission alone must not invent a missing row');
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  assert.equal(f.events.filter(e=>['/_internal/reaped','/_internal/stopped'].includes(e.path)).length,0,
               'no terminal/cap-release message may cross into Project');
  assert.equal(f.revocations.length,revokedBefore,'unknown omission cannot revoke the worker');
  const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
  const path='/api/sessions/'+session+'/commands';
  const first=(await (await f.call(path,'POST',{kind:'stop',key:'census-unconfirmed'},actor)).json() as any).command;
  assert(first);
  assert.equal((await f.call(path+'/'+first.id+'/ack','POST',{epoch,result:{stopped:false,error:'stop_unconfirmed',reason:'stop_unconfirmed',stage:'host_stop'}})).status,200);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  assert.equal(f.events.filter(e=>['/_internal/reaped','/_internal/stopped'].includes(e.path)).length,0);
  const final=(await (await f.call(path,'POST',{kind:'stop',key:'census-qualified'},actor)).json() as any).command;
  assert(final);
  const proof={epoch,result:{stopped:true,evidence:'native_exit',native_id:native}};
  assert.equal((await f.call(path+'/'+final.id+'/ack','POST',proof)).status,200);
  assert.equal((await f.call(path+'/'+final.id+'/ack','POST',proof)).status,200);
  assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'stopped');
  assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0);
  assert.equal(f.events.filter(e=>e.path==='/_internal/stopped').length,1);
  f.database.close();
 }
});


async function commitNativeSnapshot(f:ReturnType<typeof fixture>,at:number,sequence:number,rows:unknown[]=[],finish=true){
 const {sha256Hex}=await import('../src/crypto.ts');
 const data=JSON.stringify(rows),body={snapshot_id:'aaaaaaaa-aaaa-4aaa-8aaa-'+String(sequence).padStart(12,'0'),
  started_at_ms:at,observed_at_ms:at,row_count:rows.length,chunk_count:finish?1:2,
  sha256:await sha256Hex(data),chunk_index:0,data};
 const response=await f.call('/api/native-inventory','POST',body);
 assert.equal(response.status,200,JSON.stringify(await response.clone().json()));
 return response.json() as Promise<any>;
}

test('complete native absence durably loses the exact managed attempt without inventing native exit',async()=>{
 const f=fixture(),session='full-inventory-orphan',native='77777777-7777-4777-8777-777777777777';
 const epoch=await startClaimed(f,session,native),clock=Date.now;let now=clock()+1_000;
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 try{
  Date.now=()=>now;
  for(let i=0;i<=5;i++){
   if(i){now+=60_000;f.restart();}
   assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})).status,200);
   await commitNativeSnapshot(f,now,i+1);
   if(i<5)assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  }
  const view=(await (await f.call('/api/sessions/'+session,'GET',undefined,actor)).json() as any).session;
  assert.equal(view.state,'lost');assert.equal(view.native_id,native);assert.equal(view.epoch,epoch);
  assert.equal(view.evidence,null);assert.notEqual(view.stop_confirmed,true);
  assert.equal(f.database.prepare('SELECT exit_code FROM sessions WHERE id=?').get(session)?.exit_code,null);
  assert.equal(f.database.prepare('SELECT COUNT(*) AS n FROM session_commands').get()?.n,0);
  const loss=f.events.filter(e=>e.path==='/_internal/reaped');assert.equal(loss.length,1);
  assert.equal(loss[0].body.reason,'native_inventory_absent');assert.equal(loss[0].body.lost,true);
  for(const key of ['stopped','reaped','native_exit_confirmed','exit_code','containment_empty'])assert.equal(loss[0].body[key],undefined);
  assert.equal(loss[0].body.epoch,epoch);assert.equal(loss[0].body.native_id,native);
  const snapshot=(await (await f.call('/_internal/live-sessions')).json() as any).sessions;
  assert.equal(snapshot.length,0,'logical loss must not manufacture a native observation');
  await commitNativeSnapshot(f,now,6);
  f.restart();await f.machine.alarm();
  assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,1);
  assert.equal(f.revocations.length,1);
  const liveList=await (await f.call('/api/sessions?live=1','GET',undefined,actor)).json() as any;
  assert.equal(liveList.items.some((item:any)=>item.id===session),false);
  // Reappearance cannot rewrite the recorded loss or manufacture exit. Existing
  // exact future controls and native evidence remain available on the lost row.
  now+=1000;await commitNativeSnapshot(f,now,7,[observedNative(native)]);
  assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'lost');
  const base='/api/sessions/'+session+'/commands';
  const command=(await (await f.call(base,'POST',{kind:'stop',key:'later-qualified'},actor)).json() as any).command;
  assert(command);
  assert.equal((await f.call(base+'/'+command.id+'/ack','POST',{epoch:epoch+1,result:{stopped:true,evidence:'native_exit',native_id:native}})).status,409);
  const stop={epoch,result:{stopped:true,evidence:'native_exit',native_id:native}};
  assert.equal((await f.call(base+'/'+command.id+'/ack','POST',stop)).status,200);
  assert.equal((await f.call(base+'/'+command.id+'/ack','POST',stop)).status,200);
  assert.equal((await (await f.call('/api/sessions/'+session,'GET',undefined,actor)).json() as any).session.stop_confirmed,true);
  const start=now-600000;
  f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,start);
  f.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$.timeout_seconds',1800) WHERE id=?").run(session);f.clearCache();
  const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:0,native_exit_confirmed:true,evidence:{source:'aplexer_retirement',
   containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
   native_deadline:{deadline_ms:start+1800000,exceeded:false},native_exit:{code:0,exited_at_ms:now}}};
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{...finish,native_id:'foreign'})).status,409);
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
  assert.equal((await (await f.call('/api/sessions/'+session+'/finish','POST',finish)).json() as any).duplicate,true);
  assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'lost');
  assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,1);
 }finally{Date.now=clock;f.database.close();}
});


function observedNative(native:string,state='running',worker=true){
 return {id:native,tag:'unit-native',workspace:'/tmp',engine:'codex',agent:null,profile:null,agent_profile:null,
  phase:state==='running'?'running':'exited',cwd:'/tmp',created_at_ms:null,last_activity_ms:null,state,worker_alive:worker};
}

test('complete native absence resets on every live reappearance and never uses alarm or replay age',async()=>{
 const f=fixture(),session='transient-absence',native='77777777-7777-4777-8777-777777777777';
 await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000,sequence=0;
 const state=()=>f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state;
 try{
  Date.now=()=>now;
  for(let i=0;i<4;i++){await commitNativeSnapshot(f,now,++sequence);now+=60000;}
  // Reappearance and disappearance are both committed before any alarm runs.
  await commitNativeSnapshot(f,now,++sequence,[observedNative(native)]);
  now+=1;await commitNativeSnapshot(f,now,++sequence);
  for(let i=0;i<4;i++){now+=60000;await commitNativeSnapshot(f,now,++sequence);}
  assert.equal(state(),'running');
  const marker=structuredClone(f.kv.get('native-absence:'+session));
  assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})).status,200);
  for(let i=0;i<3;i++){await commitNativeSnapshot(f,now,sequence);await f.machine.alarm();}
  assert.deepEqual(f.kv.get('native-absence:'+session),marker);
  assert.equal(state(),'running');
  now+=60000;await commitNativeSnapshot(f,now,++sequence);assert.equal(state(),'lost');
 }finally{Date.now=clock;f.database.close();}
});

test('complete native absence cannot bridge stale partial equal-time or changed-attempt observations',async()=>{
 for(const mode of ['gap','partial','equal-time','epoch','native','operation','late-kv']){
  const f=fixture(),session='absence-negative-'+mode,native='77777777-7777-4777-8777-777777777777';
  await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000;
  try{
   Date.now=()=>now;
   for(let i=0;i<5;i++){await commitNativeSnapshot(f,now,i+1);now+=60000;}
   if(mode==='gap')now+=LIVE_SNAPSHOT_TTL_MS;
   if(mode==='epoch'||mode==='native'||mode==='operation')f.onKvPut(key=>{
    if(!key.startsWith('native-absence:'))return;
    const assignment=mode==='epoch'?'epoch=epoch+1':mode==='native'?"native_id='88888888-8888-4888-8888-888888888888'":"operation_id='changed-operation'";
    f.database.prepare('UPDATE sessions SET '+assignment+' WHERE id=?').run(session);f.clearCache();f.onKvPut(undefined);
   });
   if(mode==='late-kv')f.onKvPut(key=>{if(key.startsWith('native-absence:')){now+=LIVE_SNAPSHOT_TTL_MS+1;f.onKvPut(undefined);}});
   if(mode==='equal-time'){now-=60000;await commitNativeSnapshot(f,now,6);}
   else await commitNativeSnapshot(f,now,6,[],mode!=='partial');
   assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'running',mode);
   assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0,mode);
  }finally{Date.now=clock;f.database.close();}
 }
});

test('complete native absence uses live inventory predicate without manufacturing terminal exit',async()=>{
 for(const mode of ['live','terminal','unknown-worker','live-heartbeat']){
  const f=fixture(),session='inventory-predicate-'+mode,native='77777777-7777-4777-8777-777777777777';
  await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000;
  try{
   Date.now=()=>now;
   for(let i=0;i<=5;i++){
    const rows=mode==='live'?[observedNative(native)]:mode==='terminal'?[observedNative(native,'exited',false)]
     :mode==='unknown-worker'?[{...observedNative(native),state:'unknown',worker_alive:null}]:[];
    if(mode==='live-heartbeat')assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
     session_id:session,native_id:native,phase:'running',last_activity_at:now,exit_code:null,containment_empty:false,
    }]})).status,200);
    await commitNativeSnapshot(f,now,i+1,rows);if(i<5)now+=60000;
   }
   assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,['live','live-heartbeat','unknown-worker'].includes(mode)?'running':'lost',mode);
   assert.equal(f.database.prepare('SELECT evidence_json FROM sessions WHERE id=?').get(session)?.evidence_json,null);
   assert.equal(f.database.prepare('SELECT COUNT(*) AS n FROM session_commands').get()?.n,0);
  }finally{Date.now=clock;f.database.close();}
 }
});


async function lossProjectFixture(receipt:any){
 const {ProjectDO}=await import('../src/project-do.ts');
 const db=new DatabaseSync(':memory:'),releases:any[]=[];let alarm:number|null=null;
 const ctx:any={id:{toString:()=> 'project-test'},storage:{sql:{exec(q:string,...args:any[]){
  const p=db.prepare(q);let rows:any[]=[],written=0;if(p.columns().length)rows=p.all(...args);else written=Number(p.run(...args).changes);
  return {toArray:()=>rows,rowsRead:rows.length,rowsWritten:written};
 }},transactionSync(fn:()=>unknown){db.exec('BEGIN');try{const r=fn();db.exec('COMMIT');return r;}catch(e){db.exec('ROLLBACK');throw e;}},
 async getAlarm(){return alarm;},async setAlarm(at:number){alarm=at;},async deleteAlarm(){alarm=null;}},blockConcurrencyWhile:(fn:()=>unknown)=>Promise.resolve(fn())};
 const unused={idFromName:(id:string)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{
  const request=input instanceof Request?input:new Request(input,init);
  if(new URL(request.url).pathname==='/_internal/session-cap/release')releases.push(await request.json());
  return Response.json({ok:true});
 }})};
 const project=new ProjectDO(ctx,{CONTROL:unused,MACHINES:unused,ACCOUNTS:unused,MAILBOXES:unused} as any);
 const call=(path:string,body:any)=>project.fetch(new Request('https://project.test'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}));
 await project.fetch(new Request('https://project.test/_metrics'));
 db.prepare(`INSERT INTO intakes(id,project,title,text,acceptance_criteria_json,status,assigned_machine_id,session_id,created_at,updated_at)
  VALUES(?,'project-test','test','test','[]','in-progress',?,?,?,?)`).run(receipt.intake_id,receipt.machine_id,receipt.session_id,Date.now(),Date.now());
 db.prepare(`INSERT INTO dispatch_sagas(operation_id,request_digest,request_key,intake_id,session_id,machine_id,attempt_operation_id,
  launch_spec_json,native_id,epoch,state,attempt,created_at,updated_at) VALUES(?,'digest','key',?,?,?,?,'{}',?,?,'running',0,?,?)`)
  .run(receipt.operation_id,receipt.intake_id,receipt.session_id,receipt.machine_id,receipt.attempt_operation_id,receipt.native_id,receipt.epoch,Date.now(),Date.now());
 return {db,call,releases};
}

test('complete native absence Project boundary rejects false exit and stale binding then records one truthful loss',async()=>{
 const f=fixture(),session='project-native-loss',native='77777777-7777-4777-8777-777777777777';
 await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000,p:Awaited<ReturnType<typeof lossProjectFixture>>|undefined;
 try{
  Date.now=()=>now;
  for(let i=0;i<=5;i++){await commitNativeSnapshot(f,now,i+1);if(i<5)now+=60000;}
  const receipt=f.events.find(e=>e.path==='/_internal/reaped')!.body;p=await lossProjectFixture(receipt);
  for(const patch of [{epoch:receipt.epoch+1},{native_id:'foreign-native'},
    {native_inventory_absence:{...receipt.native_inventory_absence,observations:1}},
    {native_inventory_absence:{...receipt.native_inventory_absence,latest:receipt.native_inventory_absence.first}},
    {stopped:true},{reaped:true},{native_exit_confirmed:true},{exit_code:0},{containment_empty:true}]){
   const response=await p.call('/_internal/reaped',{...receipt,...patch});assert([400,409].includes(response.status),JSON.stringify(patch));
   assert.equal(p.db.prepare('SELECT state FROM dispatch_sagas').get()?.state,'running');assert.equal(p.releases.length,0);
  }
  assert.equal((await p.call('/_internal/reaped',receipt)).status,200);
  const final=JSON.parse(p.db.prepare('SELECT final_evidence_json FROM intakes').get()!.final_evidence_json as string);
  assert.equal(final.lost,true);assert.equal(final.native_outcome,'unconfirmed');assert.equal(final.reaped,false);
  assert.equal(final.stopped,undefined);assert.equal(final.native_exit_confirmed,undefined);assert.equal(final.exit_code,undefined);
  assert.equal(final.native_id,native);assert.equal(p.db.prepare('SELECT last_reason FROM dispatch_sagas').get()?.last_reason,'native_inventory_absent');
  // Delivery retries validate the original observation time, not a renewed window.
  now+=600000;assert.equal((await (await p.call('/_internal/reaped',receipt)).json() as any).duplicate,true);
  assert.deepEqual(await (await p.call('/_internal/started',receipt)).json(),{started:false,lost:true,duplicate:true});
  assert.deepEqual(await (await p.call('/_internal/claim',receipt)).json(),{claimed:false,lost:true,duplicate:true});
  assert.equal(p.db.prepare("SELECT COUNT(*) AS n FROM intake_events WHERE kind='session_lost'").get()?.n,1);
  assert.equal(p.releases.length,2,'existing idempotent start-reservation release is preserved');
 }finally{Date.now=clock;p?.db.close();f.database.close();}
});


test('complete native absence resets unknown and conflicting UUID presence instead of treating it as omission',async()=>{
 for(const [state,alive] of [['running',null],['unknown',null],['exited',true],['running',false]] as const){
  const f=fixture(),session='uncertain-native-'+state+'-'+alive,native='77777777-7777-4777-8777-777777777777';
  await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000;
  try{
   Date.now=()=>now;
   for(let i=0;i<5;i++){await commitNativeSnapshot(f,now,i+1);now+=60000;}
   await commitNativeSnapshot(f,now,6,[{...observedNative(native),state,worker_alive:alive}]);
   assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'running',state+'/'+alive);
   assert.equal(f.kv.has('native-absence:'+session),false,'uncertain/conflicting presence resets the absence chain');
   for(let i=0;i<5;i++){now+=60000;await commitNativeSnapshot(f,now,i+7);}
   assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'running','new omission has not passed its own grace');
   now+=60000;await commitNativeSnapshot(f,now,12);
   assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'lost','genuine later omission still converges');
   assert.equal(f.database.prepare('SELECT evidence_json FROM sessions WHERE id=?').get(session)?.evidence_json,null);
  }finally{Date.now=clock;f.database.close();}
 }
});


test('complete native absence cannot bridge a committed reappearance whose KV reset fails',async()=>{
 const f=fixture(),session='failed-presence-reset',native='77777777-7777-4777-8777-777777777777';
 await startClaimed(f,session,native);const clock=Date.now;let now=clock()+1000;
 try{
  Date.now=()=>now;
  for(let i=0;i<4;i++){await commitNativeSnapshot(f,now,i+1);now+=60000;}
  f.onKvDelete(()=>{throw new Error('synthetic KV reset failure');});
  await assert.rejects(()=>commitNativeSnapshot(f,now,5,[observedNative(native)]));
  f.onKvDelete(undefined);
  assert(f.database.prepare('SELECT native_id FROM native_inventory_rows WHERE native_id=?').get(native),'reappearance really committed despite observer failure');
  now+=1;await commitNativeSnapshot(f,now,6);
  now+=60000;await commitNativeSnapshot(f,now,7);
  assert.equal(f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session)?.state,'running');
  assert.equal(f.events.filter(e=>e.path==='/_internal/reaped').length,0);
 }finally{Date.now=clock;f.database.close();}
});

// Real Bridge.command/Journal in an isolated child, with only the native adapter fake.
function ordinarySendHost(root:string,command:any,native:string,mode='fail'){
 const python=String.raw`
import json,os,sqlite3,subprocess,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from agent_hub_host.agent import Bridge,Journal
from agent_hub_host.native_launch import canonical
import hashlib
root=Path(sys.argv[2]);command=json.loads(sys.argv[3]);native_id=sys.argv[4];mode=sys.argv[5]
journal=Journal(root/'journal.sqlite')
try:
 with journal.db:
  journal.db.execute('INSERT OR IGNORE INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive) VALUES(?,?,?,?,?,?,?,?,?)',('op-'+command['session_id'],command['session_id'],command['epoch'],'fixture',str(root),'task-hub2-'+command['session_id'],native_id,'running',1))
 bridge=Bridge.__new__(Bridge);bridge.journal=journal
 bridge.resolve_launch_native=lambda row:(row['native_id'],None)
 effects=root/'effects.json'
 counts=json.loads(effects.read_text()) if effects.exists() else {'send':0,'capture':0}
 def fake_native(kind,*args,**kwargs):
  counts[kind]+=1;effects.write_text(json.dumps(counts))
  if mode=='queued':
   if kind=='send':return subprocess.CompletedProcess([],0,'','')
   return subprocess.CompletedProcess([],0,'busy\\nalt+m to send immediately\\nPress up to edit queued messages\\n','')
  if kind=='send':raise subprocess.TimeoutExpired('synthetic owned input',60)
  assert kind=='capture'
  return subprocess.CompletedProcess([],0,'actual owned fixture capture\\n','')
 bridge.native=fake_native
 bridge.INPUT_OBSERVE_SECONDS=0.05;bridge.INPUT_POLL_SECONDS=0.005;bridge.BUSY_WAIT_SECONDS=0.05
 if mode=='executing':
  with journal.db:bridge.begin_command(command['id'],hashlib.sha256(canonical(command).encode()).hexdigest())
 frames=[]
 class Socket:
  def send(self,raw):frames.append(json.loads(raw))
 try:bridge.dispatch({'type':'session.command','command':command},Socket(),None);error=None
 except Exception as exc:error=type(exc).__name__
 row=journal.db.execute('SELECT * FROM commands WHERE id=?',(command['id'],)).fetchone()
 queued=journal.db.execute('SELECT * FROM outbox WHERE key=?',('command:'+command['id'],)).fetchone()
 launch=journal.db.execute('SELECT state,native_id FROM launches WHERE session_id=?',(command['session_id'],)).fetchone()
 print(json.dumps({'result':json.loads(row['result']) if row and row['result'] else None,'frame':frames[0] if frames else None,'error_class':error,'command_state':row['state'] if row else None,'payload':json.loads(queued['payload']) if queued else None,'path':queued['path'] if queued else None,'launch':dict(launch),'effects':counts}))
finally:journal.close_thread()
`;
 const home=join(root,'home'),tmp=join(root,'tmp');mkdirSync(home,{recursive:true,mode:0o700});mkdirSync(tmp,{recursive:true,mode:0o700});
 const env:Record<string,string>={HOME:home,TMPDIR:tmp,PATH:process.env.PATH??'/usr/bin:/bin',LANG:'C.UTF-8'};
 for(const [key,value]of Object.entries(process.env))if(key.startsWith('AGENT_HUB_HEAVY_TEST_')&&value!==undefined)env[key]=value;
 const stdio:any[]=['ignore','pipe','pipe'];
 if(env.AGENT_HUB_HEAVY_TEST_HELD){fstatSync(9);while(stdio.length<9)stdio.push('ignore');stdio.push(9);}
 const child=spawnSync('python3',['-I','-S','-B','-c',python,fileURLToPath(new URL('../host',import.meta.url)),root,JSON.stringify(command),native,mode],{env,stdio,encoding:'utf8',timeout:120_000,maxBuffer:65536});
 assert.equal(child.error,undefined);assert.equal(child.status,0,'isolated actual Host fixture setup must settle');
 return JSON.parse(child.stdout);
}

async function sendQueueFixture(){
 const f=fixture(),sender='uncertain-sender',other='other-capture';
 const native='11111111-2222-4333-8444-555555555555',otherNative='22222222-2222-4222-8222-222222222222';
 const epoch=await startClaimed(f,sender,native);await startClaimed(f,other,otherNative);
 const row=f.database.prepare('SELECT launch_json FROM sessions WHERE id=?').get(sender) as any;
 f.database.prepare('UPDATE sessions SET launch_json=? WHERE id=?').run(JSON.stringify({...JSON.parse(row.launch_json),interactive:true}),sender);f.clearCache();
 const {socket,frames}=captureSocket(f);
 const made=await f.call('/api/sessions/'+sender+'/commands','POST',{kind:'send',text:'synthetic input',key:'ordinary-send-once'},captureOperator);assert.equal(made.status,201);
 const send=(await made.json() as any).command;
 f.database.prepare('UPDATE session_commands SET created_at=1 WHERE id=?').run(send.id);
 const madeCapture=await f.call('/api/sessions/'+other+'/commands','POST',{kind:'capture',mode:'screen',key:'other-capture-once'},captureOperator);assert.equal(madeCapture.status,201);
 const capture=(await madeCapture.json() as any).command;
 frames.length=0;await(f.machine as any).sendPendingCommands(socket,'h1');
 assert.equal(frames[0].command.id,send.id);
 assert.ok(frames.some(m=>m.command.id===capture.id),'other-session capture dispatches without head-of-line blocking');
 return{f,sender,other,native,otherNative,epoch,send,capture,socket,frames};
}

test('a send the engine left in its composer queue is a failed/unconfirmed send end to end, idempotent on replay and in history',async()=>{
 const q=await sendQueueFixture();let root:string|undefined;
 try{
  const base=fileURLToPath(new URL('../../.local/tmp/',import.meta.url));mkdirSync(base,{recursive:true,mode:0o700});root=mkdtempSync(join(base,'queued-send-'));
  const report=ordinarySendHost(root,q.send,q.native,'queued');
  assert.deepEqual(report.result,{error:'native_input_queued',reason:'native_input_queued'});
  assert.notEqual(report.payload?.result?.delivery,'native_acknowledged');
  assert.equal((await q.f.call(report.path,'POST',report.payload)).status,200);
  const row=q.f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(q.send.id) as any;
  assert.equal(row.state,'failed','typed negative is never stored as acked');
  const listing=await(await q.f.call('/api/sessions/'+q.sender+'/commands?command_id='+q.send.id,'GET',undefined,captureOperator)).json() as any;
  assert.equal(listing.commands[0].state,'failed');assert.equal(listing.commands[0].ack.error,'native_input_queued');
  const replay=await q.f.call('/api/sessions/'+q.sender+'/send','POST',{key:'ordinary-send-once',body:'synthetic input'},captureOperator);
  const legacy=await replay.json() as any;assert.equal(legacy.delivery,'unconfirmed');assert.equal(legacy.state,'failed');
  assert.equal((await q.f.call(report.path,'POST',report.payload)).status,200,'idempotent replay of the same ack');
  assert.equal((q.f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(q.send.id) as any).state,'failed');
 }finally{q.f.database.close();if(root)rmSync(root,{recursive:true,force:true});}
});

test('ordinary send uncertainty joined real Host error event releases other-session capture without delivery or custody change',async()=>{
 const q=await sendQueueFixture();let root:string|undefined;
 try{
  const base=fileURLToPath(new URL('../../.local/tmp/',import.meta.url));mkdirSync(base,{recursive:true,mode:0o700});root=mkdtempSync(join(base,'ordinary-send-joined-'));
  const report=ordinarySendHost(root,q.send,q.native);
  q.frames.length=0;await(q.f.machine as any).sendPendingCommands(q.socket,'h1');assert.ok(q.frames.some(m=>m.command.id===q.send.id),'unsettled send remains pending before settlement');
  assert.deepEqual(report.result,{error:'command_outcome_uncertain',reason:'command_outcome_uncertain'});
  assert.equal(report.command_state,'done');assert.equal(report.effects.send,1);assert.equal(report.launch.state,'running');
  assert.equal(report.path,null);assert.equal(report.payload,null,'negative uncertainty must never use normal ACK on old servers');
  assert.equal(report.frame.type,'host.error');assert.equal(report.frame.epoch,q.epoch);assert.equal(report.frame.operation_id,'op-'+q.sender);assert.equal(report.frame.native_id,q.native);
  await q.f.machine.webSocketMessage(q.socket as any,JSON.stringify(report.frame));
  assert.equal(q.frames.at(-1).command.id,q.capture.id);
  const listing=await(await q.f.call('/api/sessions/'+q.sender+'/commands?command_id='+q.send.id,'GET',undefined,captureOperator)).json() as any;
  assert.equal(listing.commands[0].state,'failed');assert.deepEqual(listing.commands[0].ack,report.result);
  const replay=await q.f.call('/api/sessions/'+q.sender+'/send','POST',{key:'ordinary-send-once',body:'synthetic input'},captureOperator);
  const legacy=await replay.json() as any;assert.equal(legacy.delivery,'unconfirmed');assert.equal(legacy.state,'failed');
  const again=ordinarySendHost(root,q.send,q.native);assert.equal(again.effects.send,1);assert.deepEqual(again.frame,report.frame);assert.equal(again.payload,null);
  await q.f.machine.webSocketMessage(q.socket as any,JSON.stringify(again.frame));
  assert.equal((q.f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(q.send.id) as any).state,'failed','lost event replay is idempotent');
  const captured=ordinarySendHost(root,q.capture,q.otherNative);
  assert.equal(captured.effects.capture,2,'one read-only readiness poll before the single send, plus this capture');assert.equal(captured.effects.send,1);assert.match(captured.result.output,/actual owned fixture capture/);
  assert.equal((await q.f.call(captured.path,'POST',captured.payload)).status,200);
  assert.equal((q.f.database.prepare('SELECT state FROM session_commands WHERE id=?').get(q.capture.id) as any).state,'acked');
  for(const session of[q.sender,q.other])assert.equal((q.f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'running');
  assert.ok(!q.f.events.some(x=>/finish|stopped/.test(x.path)));
 }finally{q.f.database.close();if(root)rmSync(root,{recursive:true,force:true});}
});

test('ordinary send terminal error event rejects legacy loose fields stale epoch and settled STOP races',async()=>{
 const q=await sendQueueFixture();
 try{
  const event={type:'host.error',stage:'host_command',reason:'command_outcome_uncertain',session_id:q.sender,
   message_id:q.send.id,epoch:q.epoch,operation_id:'op-'+q.sender,native_id:q.native,command_kind:'send',command_state:'done'};
  const before=q.f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(q.send.id);
  const loose={type:'host.error',stage:'host_command',reason:'command_outcome_uncertain',session_id:q.sender,message_id:q.send.id};
  for(const bad of[loose,{...event,epoch:q.epoch+1},{...event,epoch:true},{...event,operation_id:'foreign'},
    {...event,native_id:q.otherNative},{...event,command_kind:'wake_send'},{...event,command_state:'executing'},
    {...event,message_id:q.capture.id}]){
   await q.f.machine.webSocketMessage(q.socket as any,JSON.stringify(bad));
   assert.deepEqual(q.f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(q.send.id),before);
  }
  const stop=await q.f.call('/api/sessions/'+q.sender+'/commands','POST',{kind:'stop',key:'qualified-stop-race'},captureOperator);assert.equal(stop.status,201);
  const command=(await stop.json() as any).command;
  assert.equal((await q.f.call('/api/sessions/'+q.sender+'/commands/'+command.id+'/ack','POST',{epoch:q.epoch,result:{stopped:true,evidence:'native_exit',native_id:q.native}})).status,200);
  const stopped=q.f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(q.send.id);
  await q.f.machine.webSocketMessage(q.socket as any,JSON.stringify(event));
  assert.deepEqual(q.f.database.prepare('SELECT state,result_json FROM session_commands WHERE id=?').get(q.send.id),stopped);
  assert.equal((q.f.database.prepare('SELECT state FROM sessions WHERE id=?').get(q.sender) as any).state,'stopped');
 }finally{q.f.database.close();}
});

test('a launcher exit 75 within seconds marks the engine unhealthy on the machine; an ordinary task exit does not',async()=>{
 const errors:string[]=[],original=console.error;
 console.error=(...args:unknown[])=>{errors.push(args.map(String).join(' '));};
 try{
  for(const [exit,expected] of [[1,false],[75,true],[127,true]] as const){
   const f=fixture(),session='fast-exit-'+exit,epoch=await startOffered(f,session);
   const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-'+exit}),send:()=>{}};
   f.sockets.push(socket);
   const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
   await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
   const native='11111111-2222-4333-8444-55555555555'+exit;
   assert.equal((await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:native})).status,201);
   const admission=f.database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get('op-'+session) as any;
   const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:exit,native_exit_confirmed:true,evidence:{
    source:'aplexer_status',native_identity:{id:native,tag:'task-hub2-'+session,workspace:binding.resolved_workspace},
    containment_empty:true,native_exit:{code:exit,exited_at_ms:Date.now()},native_deadline:{deadline_ms:admission.observed_at+1800_000,exceeded:false}}};
   assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,201);
   const view=await (await f.call('/_internal/routing')).json() as any;
   if(expected){
    const reason='native_exit_'+exit;
    assert.deepEqual(view.unhealthy_engines?.map((row:any)=>[row.engine,row.reason,row.session_id]),[['codex',reason,session]]);
    assert.equal(view.unhealthy_engines[0].gated,true);
    assert.ok(errors.some(line=>line.includes('ENGINE_UNHEALTHY')&&line.includes(reason)),errors.join('\n'));
   }else assert.equal(view.unhealthy_engines,undefined,JSON.stringify(view.unhealthy_engines));
  }
 }finally{console.error=original;}
});

for(const failure of ['host_gh_auth_unavailable','host_gh_auth_timeout']){
test(`GitHub gate preserves ${failure} in launch refusal reporting`,async()=>{
 const errors:string[]=[],original=console.error;
 console.error=(...args:unknown[])=>{errors.push(args.map(String).join(' '));};
 try{
  const f=fixture(),session='gh-gate-refusal',epoch=await startOffered(f,session);
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-gh'}),send:()=>{}};
  f.sockets.push(socket);
  const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
  await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
  const finish={operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,failure_reason:failure};
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
  const view=await (await f.call('/_internal/routing')).json() as any;
  if(failure==='host_gh_auth_unavailable'){
   assert.deepEqual(view.unhealthy_engines?.map((row:any)=>[row.engine,row.mode,row.reason,row.session_id,row.gated]),
     [['codex','headless',failure,session,false]]);
   assert.ok(errors.some(line=>line.includes('LAUNCH_QUARANTINED')&&line.includes(failure)),errors.join('\n'));
  }else{
   assert.equal(view.unhealthy_engines,undefined);
  }
  const attention=f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session) as any;
  assert.equal(attention?.reason,failure);
  const forwarded=f.events.find((req:any)=>req.path.includes('/_internal/reaped'));
  assert.equal(forwarded?.body?.failure_reason,failure);
 }finally{console.error=original;}
});
}

test('intake 2699b8d7: a fast nonzero exit of an interactive pane quarantines that engine and mode, not headless',async()=>{
 const errors:string[]=[],original=console.error;
 console.error=(...args:unknown[])=>{errors.push(args.map(String).join(' '));};
 try{
  const f=fixture();
  const fail=async(session:string,interactive:boolean,n:number)=>{
   const epoch=await startOffered(f,session,interactive);
   const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-'+session}),send:()=>{}};
   f.sockets.push(socket);
   const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
   await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
   const native='11111111-2222-4333-8444-5555555555'+String(n).padStart(2,'0');
   assert.equal((await f.call('/api/sessions/'+session+'/started','POST',{operation_id:'op-'+session,epoch,native_id:native})).status,201);
   const admission=f.database.prepare('SELECT observed_at FROM launch_admissions WHERE operation_id=?').get('op-'+session) as any;
   assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',{operation_id:'op-'+session,epoch,native_id:native,exit_code:1,native_exit_confirmed:true,evidence:{
    source:'aplexer_status',native_identity:{id:native,tag:'task-hub2-'+session,workspace:binding.resolved_workspace},
    containment_empty:true,native_exit:{code:1,exited_at_ms:Date.now()},native_deadline:{deadline_ms:admission.observed_at+1800_000,exceeded:false}}})).status,201);
   return (await (await f.call('/_internal/routing')).json() as any).unhealthy_engines;
  };
  assert.equal(await fail('lq-headless',false,1),undefined,'an ordinary headless task exit stays unquarantined');
  const first=await fail('lq-interactive-1',true,2);
  assert.deepEqual(first?.map((row:any)=>[row.engine,row.mode,row.reason,row.session_id,row.gated]),[['codex','interactive','native_exit_1','lq-interactive-1',false]]);
  assert.ok(first[0].until>Date.now()&&first[0].until<=Date.now()+16*60_000,'first hold is the 15 minute base');
  const second=await fail('lq-interactive-2',true,3);
  assert.equal(second.length,1);
  assert.ok(second[0].until>Date.now()+25*60_000,'a repeat failure backs off to 30 minutes');
  assert.ok(errors.some(line=>line.includes('LAUNCH_QUARANTINED')&&line.includes('interactive')),errors.join('\n'));
 }finally{console.error=original;}
});

test('engine_binary_unavailable launch failure marks engine unhealthy and preserves failure_reason',async()=>{
 const errors:string[]=[],original=console.error;
 console.error=(...args:unknown[])=>{errors.push(args.map(String).join(' '));};
 try{
  const f=fixture(),session='preflight-bin-missing',epoch=await startOffered(f,session);
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-bin'}),send:()=>{}};
  f.sockets.push(socket);
  const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
  await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
  const finish={operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,failure_reason:'engine_binary_unavailable'};
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
  const view=await (await f.call('/_internal/routing')).json() as any;
  assert.deepEqual(view.unhealthy_engines?.map((row:any)=>[row.engine,row.reason,row.session_id]),[['codex','engine_binary_unavailable',session]]);
  const attention=f.database.prepare('SELECT reason FROM attention WHERE session_id=?').get(session) as any;
  assert.equal(attention?.reason,'engine_binary_unavailable');
  const forwarded=f.events.find((req:any)=>req.path.includes('/_internal/reaped'));
  assert.equal(forwarded?.body?.failure_reason,'engine_binary_unavailable');
  assert.ok(errors.some(line=>line.includes('ENGINE_UNHEALTHY')&&line.includes('engine_binary_unavailable')),errors.join('\n'));
 }finally{console.error=original;}
});

test('094e8ca9: machine refusal persists on the bound Gemini account through health recovery and fresh polls',async()=>{
 const sql=new NodeSqlStorage(':memory:');
 try{
  const open=()=>new AccountDO({storage:new NodeDurableStorage(sql),blockConcurrencyWhile:(fn:any)=>fn()} as any);
  let account=open();
  const accounts={idFromName:(id:string)=>id,get:(id:string)=>{
    assert.equal(id,'gemini');
    return {fetch:(r:Request)=>account.fetch(r)};
  }};
  const f=fixture(0,0,accounts),session='quota-h1',epoch=await startOffered(f,session);
  f.database.prepare("UPDATE sessions SET account_id='gemini',launch_json=json_set(launch_json,'$.engine','antigravity') WHERE id=?").run(session);
  const admin={'Content-Type':'application/json','x-hub2-actor':JSON.stringify({id:'test',kind:'operator',scopes:['operator:admin']})};
  const poll=async(reset_at:number)=>{
    const now=Date.now();
    const response=await account.fetch(new Request('https://account.test/api/account/quota',{method:'PUT',headers:admin,
      body:JSON.stringify({remaining:50,reset_at,captured_at:now,valid_until:now+300000,source:'test'})}));
    assert.equal(response.status,200);
  };
  const reset=Date.now()+86400000;
  await poll(reset);
  const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-quota'}),send:()=>{}};
  f.sockets.push(socket);
  const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
  await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
  const finish={operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,failure_reason:'quota_exhausted'};
  assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
  assert.ok(f.events.some(e=>e.path==='/_internal/reaped'&&e.body.failure_reason==='quota_exhausted'));
  await f.call('/api/heartbeat','POST',{labels:[],engines:['antigravity'],capabilities:['headless'],
    engine_health_checks:{antigravity:{ok:true,checked_at:Date.now()}}});
  account=open();
  await poll(reset+86400000);
  for(const path of ['routing','routing-snapshot']){
    const view=await (await account.fetch(new Request('https://account.test/_internal/'+path))).json() as any;
    assert.equal(view.quota.remaining,50);
    assert.deepEqual(view.quota_refusal,{reset_at:reset});
  }
 }finally{sql.close();}
});

test('intake f488c75c AC3: per-machine health gate persists until a real check passes after failed_at',async()=>{
 const f=fixture(),session='preflight-go-gate',epoch=await startOffered(f,session);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-go'}),send:()=>{}};
 f.sockets.push(socket);
 const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
 const finish={operation_id:'op-'+session,epoch,native_id:null,launch_failed:true,no_dispatch:true,
  failure_reason:'engine_auth_check_unavailable',detail:'Engine authentication check failed (step=model_list failure=invalid_response)'};
 assert.equal((await f.call('/api/sessions/'+session+'/finish','POST',finish)).status,200);
 const view1=await (await f.call('/_internal/routing')).json() as any;
 assert.equal(view1.unhealthy_engines?.length,1);
 assert.equal(view1.unhealthy_engines[0].engine,'codex');
 assert.equal(view1.unhealthy_engines[0].reason,'engine_auth_check_unavailable');
 assert.equal(view1.unhealthy_engines[0].gated,true);
 assert.equal(view1.unhealthy_engines[0].detail,'Engine authentication check failed before the session started.');
 const failedAt=view1.unhealthy_engines[0].failed_at;

 // Heartbeat returns unhealthy_engines and a stale check (checked_at < failed_at) cannot clear the gate.
 const hbStale=await (await f.call('/api/heartbeat','POST',{os:'windows',arch:'x64',labels:[],engines:['claude'],capabilities:['headless'],
  engine_health_checks:{codex:{ok:true,checked_at:failedAt-1000}}})).json() as any;
 assert.deepEqual(hbStale.unhealthy_engines,['codex']);
 const view2=await (await f.call('/_internal/routing')).json() as any;
 assert.equal(view2.unhealthy_engines?.length,1,'stale health check does not clear the gate');

 // A real health check passing at or after failed_at clears the gate.
 const hbOk=await (await f.call('/api/heartbeat','POST',{os:'windows',arch:'x64',labels:[],engines:['claude','codex'],capabilities:['headless'],
  engine_health_checks:{codex:{ok:true,checked_at:Date.now()}}})).json() as any;
 assert.equal(hbOk.unhealthy_engines,undefined);
 const view3=await (await f.call('/_internal/routing')).json() as any;
 assert.equal(view3.unhealthy_engines,undefined,'passing health check restores engine');
});

test('intake 0852bf19: failing stop on another session never head-of-line blocks interactive send/capture or command ledger acks',async()=>{
 const f=fixture();
 const stuckEpoch=await startClaimed(f,'stuck-stop-session','11111111-1111-4111-8111-111111111111');
 const liveEpoch=await startClaimed(f,'live-ag-session','22222222-2222-4222-8222-222222222222');
 f.database.prepare("UPDATE sessions SET launch_json=? WHERE id=?").run(
  JSON.stringify({workspace:'/tmp',engine:'antigravity',model:'gemini-4-carbon-medium',prompt:'work',interactive:true}),'live-ag-session');
 f.clearCache();
 const operator={'x-hub2-actor':JSON.stringify({id:'human:operator',kind:'operator',scopes:['operator:admin']})};
 const frames:any[]=[];
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-0852'}),send:(value:string)=>frames.push(JSON.parse(value))};
 f.sockets.push(socket);

 // Unrelated session has a pending stop that stays unacked (e.g. native_identity_mismatch on hetzner-aplexer).
 const stopRes=await f.call('/api/sessions/stuck-stop-session/commands','POST',{kind:'stop',key:'stuck-stop-1',reason:'cleanup'},operator);
 assert.equal(stopRes.status,201);
 const stopCmd=(await stopRes.json() as any).command;
 frames.length=0;

 // Interactive Antigravity session receives a send: must be dispatched immediately alongside the stuck stop.
 const send1Res=await f.call('/api/sessions/live-ag-session/commands','POST',{kind:'send',key:'send-1',text:'unique-prompt-1'},operator);
 assert.equal(send1Res.status,201);
 const send1=(await send1Res.json() as any).command;
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===send1.id),'send must not be blocked behind unrelated stop');

 // A second send on the same session stays strictly FIFO behind send-1, while a read-only capture --screen dispatches immediately.
 frames.length=0;
 const send2Res=await f.call('/api/sessions/live-ag-session/commands','POST',{kind:'send',key:'send-2',text:'unique-prompt-2'},operator);
 assert.equal(send2Res.status,201);
 const send2=(await send2Res.json() as any).command;
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===send1.id));
 assert.ok(!frames.some(m=>m.type==='session.command'&&m.command.id===send2.id),'second send must wait for first send ack');

 frames.length=0;
 const capRes=await f.call('/api/sessions/live-ag-session/commands','POST',{kind:'capture',mode:'screen',key:'cap-1'},operator);
 assert.equal(capRes.status,201);
 const cap=(await capRes.json() as any).command;
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===cap.id),'capture --screen must dispatch even while send and unrelated stop are pending');

 // Reconnect re-dispatches pending send-1 and capture; host acks both -> ledger matches delivery (state=acked, non-null ack).
 frames.length=0;
 await (f.machine as any).sendPendingCommands(socket,'h1');
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===stopCmd.id));
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===send1.id));
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===cap.id));
 assert.ok(!frames.some(m=>m.type==='session.command'&&m.command.id===send2.id));

 frames.length=0;
 assert.equal((await f.call(`/api/sessions/live-ag-session/commands/${cap.id}/ack`,'POST',{epoch:liveEpoch,result:{output:'screen-line-1'}})).status,200);
 assert.equal((await f.call(`/api/sessions/live-ag-session/commands/${send1.id}/ack`,'POST',{epoch:liveEpoch,result:{delivery:'native_acknowledged'}})).status,200);
 // Acking send-1 immediately releases send-2 over the socket.
 assert.ok(frames.some(m=>m.type==='session.command'&&m.command.id===send2.id),'second send dispatches as soon as first send acks');
 assert.equal((await f.call(`/api/sessions/live-ag-session/commands/${send2.id}/ack`,'POST',{epoch:liveEpoch,result:{delivery:'native_acknowledged'}})).status,200);

 // Verify operator-visible command ledger reflects all three terminal acks (no silent pending/ack:null split).
 const listRes=await f.call('/api/sessions/live-ag-session/commands','GET',undefined,operator);
 assert.equal(listRes.status,200);
 const byId=new Map(((await listRes.json() as any).commands as any[]).map(c=>[c.id,c]));
 assert.equal(byId.get(send1.id).state,'acked');
 assert.deepEqual(byId.get(send1.id).ack,{delivery:'native_acknowledged'});
 assert.equal(byId.get(cap.id).state,'acked');
 assert.equal(byId.get(cap.id).ack.output,'screen-line-1');
 assert.equal(byId.get(send2.id).state,'acked');
 assert.deepEqual(byId.get(send2.id).ack,{delivery:'native_acknowledged'});
 assert.equal(stuckEpoch,1);
});

// Progress watchdog (intake 85929613): the machine stops a session on the
// project's no-progress request only when a watchdog-capable host reports the
// native work signal (output log writes, agent hooks) silent for the whole
// window. PTY last_activity_at stays at launch time for headless engines, so a
// host without progress_at (older release) never gets a session stopped.
async function watchdogStop(progressAgoMs:number|null,staleLiveness=false,pendingStop:false|true|'acked'|'failed'=false,laterMs=0){
 const f=fixture(),session='watchdog-'+String(progressAgoMs)+(staleLiveness?'-stale':''),native='11111111-2222-4333-8444-555555555555';
 const epoch=await startClaimed(f,session,native),now=Date.now();
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
  session_id:session,native_id:native,phase:'running',last_activity_at:now-3*60*60_000,exit_code:null,containment_empty:false,
  ...(progressAgoMs===null?{}:{progress_age_ms:progressAgoMs}),
 }]})).status,200);
 if(staleLiveness)f.database.prepare('UPDATE machine_liveness SET observed_at=? WHERE singleton=1').run(now-LIVE_SNAPSHOT_TTL_MS-1);
 if(pendingStop)f.database.prepare(`INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,text,state,result_json,created_at,updated_at)
  VALUES('operator-stop',?,'h1',?,'operator','digest','stop',NULL,?,'{}',?,?)`).run(session,epoch,pendingStop===true?'pending':pendingStop,now,now);
 f.clearCache();
 const realNow=Date.now;
 if(laterMs)Date.now=()=>realNow()+laterMs;
 let r:Response;
 try{r=await f.call('/_internal/progress-stop','POST',{session_id:session,epoch,attempt_operation_id:'op-'+session});}finally{Date.now=realNow;}
 assert.equal(r.status,200);
 const stops=f.database.prepare("SELECT request_key,result_json FROM session_commands WHERE session_id=? AND kind='stop'").all(session) as any[];
 const view=await f.call('/api/sessions/'+session,'GET',undefined,{'x-hub2-actor':JSON.stringify({id:'operator',kind:'operator',scopes:['operator:admin']})});
 return{result:await r.json() as any,stops,shown:(await view.json() as any).session};
}

test('progress watchdog stops a natively silent running session',async()=>{
 const {result,stops,shown}=await watchdogStop(31*60_000);
 assert.equal(shown.progress_state,'stalled');
 assert.equal(shown.progress_age_ms,31*60_000);
 assert.equal(shown.attention.reason,'silent_no_progress');
 assert.equal(result.stopped,true);assert.equal(result.outcome,'stop_requested');
 assert.equal(stops.length,1);assert.match(stops[0].request_key,/^progress-watchdog:/);
 assert.equal(JSON.parse(stops[0].result_json).reason,'silent_no_progress');
});

test('refused or timed-out cancellation never counts as a stop intent after dispatch',async()=>{
 const actor={'x-hub2-actor':JSON.stringify({id:'admin',kind:'operator',scopes:['operator:admin']})};
 for(const timeout of [false,true]){
  for(const withWatchdog of [false,true]){
   const f=fixture(),session='cancel-dispatch-then-finish',native='11111111-2222-4333-8444-555555555555';
   const epoch=await startClaimed(f,session,null),base='/api/sessions/'+session,now=Date.now();
   const queued=await f.call(base+'/cancel','POST',{key:'cancel-dispatch'},actor);
   assert.equal(queued.status,202);
   const {command_id:id}=await queued.json() as any;
   f.database.prepare("UPDATE sessions SET state='running',native_id=?,launch_json=json_set(launch_json,'$.timeout_seconds',7200) WHERE id=?").run(native,session);
   f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run('op-'+session,session,epoch,now);
   f.clearCache();
   if(timeout){
    f.database.prepare('UPDATE session_commands SET created_at=? WHERE id=?').run(now-61000,id);
    await f.machine.alarm();
   }else{
    const result={stopped:false,error:'session_not_cancellable',reason:'session_not_cancellable'};
    assert.equal((await f.call(base+'/commands/'+id+'/ack','POST',{epoch,result})).status,200);
   }
   assert.equal((await f.call(base+'/cancel','POST',{key:'cancel-dispatch'},actor)).status,409);
   assert.deepEqual({...f.database.prepare('SELECT kind,state FROM session_commands WHERE id=?').get(id)},
    {kind:'cancel',state:'failed'});
   if(withWatchdog){
    assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
     session_id:session,native_id:native,phase:'running',last_activity_at:now-31*60_000,exit_code:null,containment_empty:false,progress_age_ms:31*60_000,
    }]})).status,200);
    const {outcome}=await (await f.call('/_internal/progress-stop','POST',{
     session_id:session,epoch,attempt_operation_id:'op-'+session,
    })).json() as any;
    assert.equal(outcome,'stop_requested');
   }
   const finish={operation_id:'op-'+session,epoch,native_id:native,exit_code:1,native_exit_confirmed:true,evidence:{
    source:'aplexer_status',containment_empty:true,native_identity:{id:native,tag:'task-hub2-'+session,workspace:'/tmp'},
    native_exit:{code:1,exited_at_ms:Date.now()},native_deadline:{deadline_ms:now+7200_000,exceeded:false},
   }};
   const finished=await f.call(base+'/finish','POST',finish);
   assert.equal(finished.status,201,await finished.clone().text());
   const receipt=f.events.find(event=>event.path==='/_internal/finish')?.body;
   assert.equal(receipt?.stop_requested,withWatchdog);
   assert.equal(receipt?.watchdog_stop,withWatchdog?true:undefined);
  }
 }
});

test('progress watchdog never stops a session whose output log or hooks moved recently',async()=>{
 const {result,stops}=await watchdogStop(60_000);
 assert.equal(result.stopped,false);assert.equal(result.reason,'recent_activity');assert.equal(stops.length,0);
});

test('progress watchdog never stops on a legacy host without progress reports or a stale host snapshot',async()=>{
 const legacy=await watchdogStop(null);
 assert.equal(legacy.result.stopped,false);assert.equal(legacy.result.reason,'activity_unknown');assert.equal(legacy.stops.length,0);
 const stale=await watchdogStop(31*60_000,true);
 assert.equal(stale.result.stopped,false);assert.equal(stale.result.reason,'host_liveness_stale');assert.equal(stale.stops.length,0);
});

test('progress watchdog never adds a stop after an operator stop of the epoch (pending, acked or failed)',async()=>{
 for(const state of [true,'acked','failed'] as const){
  const {result,stops}=await watchdogStop(31*60_000,false,state);
  assert.equal(result.stopped,false);assert.equal(result.reason,'stop_already_requested');
  assert.deepEqual(stops.map(row=>row.request_key),['operator']);
 }
});

test('progress watchdog counts only silence the host observed, not time since its last snapshot',async()=>{
 // Snapshot said 29 min silent; 80 s later (snapshot still fresh) is not 30 min of observed silence.
 const {result,stops}=await watchdogStop(29*60_000,false,false,80_000);
 assert.equal(result.stopped,false);assert.equal(result.reason,'recent_activity');assert.equal(stops.length,0);
});

test('intake 5d958e2d: an interactive no-native reap gates that engine interactive here until an interactive start reaches running',async()=>{
 const f=fixture(),session='nn-interactive-114ced21',epoch=await startOffered(f,session,true);
 const socket={readyState:1,deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c-nn'}),send:()=>{}};
 f.sockets.push(socket);
 const binding={version:1,requested_workspace:'relay',resolved_workspace:'/owned/enrolled/relay'};
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:session,epoch,workspace_binding:binding}));
 f.database.prepare('UPDATE sessions SET created_at=?,updated_at=? WHERE id=?').run(Date.now()-10*60_000,Date.now()-10*60_000,session);
 assert.equal((await f.call('/_internal/reap','POST',{dry_run:false})).status,200);
 assert.equal((f.database.prepare('SELECT state FROM sessions WHERE id=?').get(session) as any).state,'failed');
 const gated=(await (await f.call('/_internal/routing')).json() as any).unhealthy_engines;
 assert.deepEqual(gated?.map((row:any)=>[row.engine,row.mode,row.reason,row.session_id,row.gated]),
  [['codex','interactive','launch_timeout_no_native',session,true]],'no time lapse: the host must re-prove interactive launch');
 // A headless start reaching running there proves nothing about interactive panes.
 const headless='nn-headless-ok',headlessEpoch=await startOffered(f,headless,false);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:headless,epoch:headlessEpoch,workspace_binding:binding}));
 assert.equal((await f.call('/api/sessions/'+headless+'/started','POST',{operation_id:'op-'+headless,epoch:headlessEpoch,native_id:'11111111-2222-4333-8444-555555555591'})).status,201);
 assert.equal((await (await f.call('/_internal/routing')).json() as any).unhealthy_engines?.length,1);
 // An explicit --machine interactive canary reaching running lifts the gate.
 const canary='nn-interactive-canary',canaryEpoch=await startOffered(f,canary,true);
 await f.machine.webSocketMessage(socket as any,JSON.stringify({type:'offer_ack',session_id:canary,epoch:canaryEpoch,workspace_binding:binding}));
 assert.equal((await f.call('/api/sessions/'+canary+'/started','POST',{operation_id:'op-'+canary,epoch:canaryEpoch,native_id:'11111111-2222-4333-8444-555555555592'})).status,201);
 assert.equal((await (await f.call('/_internal/routing')).json() as any).unhealthy_engines,undefined);
});

test('a live silent worker stays pending and raises a startup warning until fenced activity arrives',async()=>{
 const f=fixture(),session='silent-start',native='11111111-2222-4333-8444-555555555555';
 const operation='op-'+session,epoch=await startClaimed(f,session,null);
 const actor={'x-hub2-actor':JSON.stringify({id:'human:operator',kind:'operator',scopes:['operator:admin']})};
 const show=async()=>((await (await f.call('/api/sessions/'+session,'GET',undefined,actor)).json()) as any).session;
 const list=async()=>((await (await f.call('/api/sessions?live=1','GET',undefined,actor)).json()) as any).items;
 const status=async()=>await (await f.call('/_internal/status')).json() as any;
 const beat=async(observation:Record<string,unknown>)=>assert.equal((await f.call('/api/heartbeat','POST',{
  labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[{
   session_id:session,native_id:native,phase:'running',last_activity_at:Date.now(),exit_code:null,
   containment_empty:false,progress_age_ms:0,...observation,
  }],
 })).status,200);

 assert.equal((await show()).state,'pending');
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(operation,session,epoch,Date.now());
 const started=await f.call('/api/sessions/'+session+'/started','POST',{
  operation_id:operation,epoch,native_id:native,first_activity_supported:true});
 assert.equal(started.status,201);
 assert.equal((await started.json() as any).state,'pending');
 assert.equal((await show()).attention,null);
 assert.equal((await show()).last_activity_at,null);

 // Transport and liveness updates carry no proof of a first action.
 await beat({});
 f.database.prepare("UPDATE sessions SET launch_json=json_set(launch_json,'$._hub_native_bound_at',?) WHERE id=?")
  .run(Date.now()-120_001,session);
 f.restart();
 assert.equal((await show()).state,'pending');
 assert.equal((await show()).attention.reason,'no_first_activity');
 assert.equal((await list())[0].startup_warning.reason,'no_first_activity');
 assert.equal((await status()).sessions[0].state,'pending');
 assert.ok((await status()).attention.some((row:any)=>row.session_id===session&&row.reason==='no_first_activity'));

 const activity={operation_id:operation,epoch,first_activity_source:'agent_output'};
 await beat({...activity,epoch:epoch+1});
 await beat({...activity,native_id:'different-native'});
 await beat({...activity,operation_id:'different-operation'});
 assert.equal((await show()).state,'pending');
 await beat(activity);
 const running=await show();
 assert.equal(running.state,'running');
 assert.equal(running.first_activity.source,'agent_output');
 assert.equal(running.attention,null);
 assert.equal((await status()).sessions[0].state,'running');
 assert.ok(!(await status()).attention.some((row:any)=>row.reason==='no_first_activity'));
 await beat({});
 f.restart();
 assert.deepEqual((await show()).first_activity,running.first_activity);
 assert.equal((await list())[0].state,'running');
});

test('an older host binding stays pending with an explicit missing-telemetry warning',async()=>{
 const f=fixture(),session='older-host',native='11111111-2222-4333-8444-555555555555';
 const operation='op-'+session,epoch=await startClaimed(f,session,null);
 f.database.prepare('INSERT INTO launch_admissions VALUES(?,?,?,?)').run(operation,session,epoch,Date.now());
 assert.equal((await f.call('/api/sessions/'+session+'/started','POST',{operation_id:operation,epoch,native_id:native})).status,201);
 const status=async()=>await (await f.call('/_internal/status')).json() as any;
 const pending=await status();
 assert.equal(pending.sessions[0].state,'pending');
 assert.equal(pending.sessions[0].startup_warning.reason,'first_activity_unavailable');
 assert.ok(pending.attention.some((row:any)=>row.session_id===session&&row.reason==='first_activity_unavailable'));

 // An upgraded host can qualify a native it already bound before upgrading.
 assert.equal((await f.call('/api/heartbeat','POST',{labels:[],engines:['codex'],capabilities:['headless'],
  native_sessions:[{session_id:session,native_id:native,phase:'running',last_activity_at:null,exit_code:null,
    containment_empty:false,operation_id:operation,epoch,first_activity_source:'agent_output'}]})).status,200);
 assert.equal((await status()).sessions[0].state,'running');
 assert.equal((await status()).sessions[0].startup_warning,undefined);
});

for(const preinstalled of [false,true])test('v10 command dispatch excludes terminal history, preinstalled='+preinstalled,async()=>{
 const f=fixture();
 await startClaimed(f,'dispatch-index',null);
 if(!preinstalled)f.database.exec('DROP INDEX command_dispatch_live');
 f.database.exec(`UPDATE hub2_schema SET version=10;
  WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<50000)
  INSERT INTO session_commands(id,session_id,machine_id,epoch,request_key,request_digest,kind,state,created_at,updated_at)
  SELECT i,'old','h1',1,i,'digest','stop','acked',i,i FROM n`);
 f.restart();
 await (f.machine as any).ready;
 assert.equal(f.database.prepare('SELECT version FROM hub2_schema').get()!.version,11);
 const plans:string[]=[];
 f.onSql((q,args)=>{
  if(q.includes('SELECT c.* FROM session_commands')) {
   const rows=f.database.prepare('EXPLAIN QUERY PLAN '+q).all(...args as any[]);
   plans.push(rows.map(row=>row.detail).join(' '));
  }
 });
 for(const stop_only of [false,true]){
  await (f.machine as any).sendPendingCommands({deserializeAttachment:()=>({stop_only})},'h1');
 }
 assert.equal(plans.length,2);
 for(const plan of plans)assert.match(plan,/SEARCH c USING INDEX command_dispatch_live/);
 f.database.close();
});
