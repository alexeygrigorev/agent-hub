import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {HOST_ALERT_RECIPIENT,HOST_DISCONNECT_ALERT_MS,MachineDO,registeredNativeEngine} from '../src/machine-do';
import {ProjectDO} from '../src/project-do';
import {HOST_INVENTORY_LOST_MS,SESSION_IDLE_MS} from '../src/session-liveness';
import worker from '../src/worker';
import {sha256Hex} from '../src/crypto';

const token='synthetic-session-register-token-000000000';
const admin={id:'human:dev',kind:'operator',scopes:['operator:admin']};
const host={id:'machine:h1',kind:'machine',resource_id:'h1',generation:'1',scopes:['machine:heartbeat','session:report']};
const nativeId='11111111-2222-4333-8444-555555555555';
function context(){
 const sql=new DatabaseSync(':memory:');let alarm:number|null=null;const kv=new Map<string,unknown>(),sockets:any[]=[];
 const ctx:any={id:{toString:()=>'ctx'},storage:{sql:{exec(q:string,...args:any[]){const s=sql.prepare(q);return {toArray:()=>s.columns().length?s.all(...args):(s.run(...args),[])};}},async get(key:string){return structuredClone(kv.get(key));},async put(key:string,value:unknown){kv.set(key,structuredClone(value));},async delete(key:string){return kv.delete(key);},transactionSync(fn:()=>unknown){sql.exec('BEGIN');try{const value=fn();sql.exec('COMMIT');return value;}catch(e){sql.exec('ROLLBACK');throw e;}},async getAlarm(){return alarm;},async setAlarm(value:number){alarm=value;},async deleteAlarm(){alarm=null;}},blockConcurrencyWhile:(fn:()=>unknown)=>Promise.resolve(fn()),getWebSockets:()=>sockets};
 return {ctx,sql,kv,sockets};
}
async function inventory(machine:MachineDO,rows:any[]){
 const raw=JSON.stringify(rows),at=Date.now(),digest=await sha256Hex(raw);
 const meta={snapshot_id:crypto.randomUUID(),started_at_ms:at-1,observed_at_ms:at,row_count:rows.length,chunk_count:1,sha256:digest,chunk_index:0,data:raw};
 const response=await machine.fetch(new Request('https://m.test/api/native-inventory',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify(meta)}));
 assert.equal(response.status,200,await response.clone().text());
}
const nativeRow=(over:any={})=>({id:nativeId,tag:'sol-analytics-dtc',workspace:'/work/dtc',engine:'codex',agent:'codex',profile:'default',agent_profile:'default',phase:'running',cwd:'/work/dtc',created_at_ms:1000,last_activity_ms:2000,state:'running',worker_alive:true,...over});

test('registers a running native session under an open intake and tracks it to a verified exit',async()=>{
 const m=context(),p=context();let machine:MachineDO,project:ProjectDO;
 const routes=new Map<string,any>();
 const control={idFromName:(id:string)=>id,get:()=>({fetch:async(input:string|Request,init?:RequestInit)=>{
  const req=input instanceof Request?input:new Request(input,init),path=new URL(req.url).pathname;
  if(path==='/_routes/register'){const b=await req.json() as any;routes.set(b.kind+':'+b.id,{id:b.id,owner:b.owner,resource_id:b.resource_id});return Response.json({registered:true});}
  if(path==='/_actors/register')return Response.json({registered:true});
  const lookup=path.match(/^\/api\/routes\/(intake|session)\/([^/]+)$/);
  if(lookup){const route=routes.get(lookup[1]+':'+decodeURIComponent(lookup[2]));return route?Response.json({route}):Response.json({error:'route_not_found'},{status:404});}
  if(path==='/_worker/revoke')return Response.json({revoked:true,absent:true});
  if(path.includes('session-cap'))return Response.json({released:true});
  return Response.json({authorized:true});
 }})};
 const env:any={CONTROL:control,MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>machine.fetch(request)})},PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>project.fetch(request)})},ACCOUNTS:control,MAILBOXES:control,HUB2_DEV_OPERATOR_TOKEN:token};
 project=new ProjectDO(p.ctx,env);machine=new MachineDO(m.ctx,env);
 const asAdmin={'x-hub2-actor':JSON.stringify(admin),'Content-Type':'application/json'};
 const create=await project.fetch(new Request('https://p.test/api/intakes?project=org/repo',{method:'POST',headers:asAdmin,body:JSON.stringify({key:'t',title:'Analytics',text:'Ship analytics',acceptance_criteria:['Analytics shipped'],code_task:false})}));
 assert.equal(create.status,201,await create.clone().text());
 const intakeId=(await create.json() as any).intake.id;routes.set('intake:'+intakeId,{id:intakeId,owner:'org/repo',resource_id:'org/repo'});
 const beat=async()=>{const r=await machine.fetch(new Request('https://m.test/api/heartbeat',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})}));assert.equal(r.status,200);return await r.json() as any;};
 await beat();await inventory(machine,[nativeRow()]);
 const register=(body:any)=>worker.fetch(new Request('https://hub.test/api/sessions/register',{method:'POST',headers:{Authorization:'Bearer '+token,Origin:'https://hub.test','Content-Type':'application/json'},body:JSON.stringify(body)}),env);
 const input={key:'reg-1',host:'h1',session:'/work/dtc:sol-analytics-dtc',intake_task_id:intakeId};
 // Refusals leave nothing behind.
 assert.equal((await register({...input,session:'/work/dtc:missing'})).status,404);
 assert.equal((await register({...input,host:'bad host'})).status,400);
 assert.equal((m.sql.prepare('SELECT count(*) AS n FROM sessions').get() as any).n,0);
 const done=await register(input);assert.equal(done.status,201,await done.clone().text());
 const receipt=await done.json() as any;
 assert.equal(receipt.registered,true);assert.equal(receipt.session.provenance,'registered');
 const sessionId=receipt.session.id;
 // Idempotent replay.
 const again=await register(input);assert.equal(again.status,200);assert.equal((await again.json() as any).session.id,sessionId);
 // The intake is tracked under its session; the machine row is running and marked registered.
 const saga=p.sql.prepare('SELECT * FROM dispatch_sagas').get() as any;
 assert.equal(saga.state,'running');assert.equal(saga.native_id,nativeId);assert.equal(JSON.parse(saga.routing_json).completion_contract,true);
 const intake=p.sql.prepare('SELECT status,session_id,assigned_machine_id FROM intakes WHERE id=?').get(intakeId) as any;
 assert.deepEqual({...intake},{status:'running',session_id:sessionId,assigned_machine_id:'h1'});
 const kinds=(p.sql.prepare('SELECT kind FROM intake_events WHERE task_id=? ORDER BY seq').all(intakeId) as any[]).map(r=>r.kind);
 assert.ok(kinds.includes('session_registered')&&kinds.includes('native_session_started'),kinds.join());
 const view=await machine.fetch(new Request('https://m.test/api/sessions/'+sessionId,{headers:{'x-hub2-actor':JSON.stringify(admin)}}));
 assert.equal(view.status,200);const shown=(await view.json() as any).session;
 assert.equal(shown.registered,true);assert.equal(shown.externally_launched,true);assert.equal(shown.state,'running');assert.equal(shown.native_tag,'sol-analytics-dtc');
 // Another intake cannot claim the same native, and a busy intake refuses a second session.
 const other=await project.fetch(new Request('https://p.test/api/intakes?project=org/repo',{method:'POST',headers:asAdmin,body:JSON.stringify({key:'o',title:'Other',text:'x',acceptance_criteria:['y'],code_task:false})}));
 const otherId=(await other.json() as any).intake.id;routes.set('intake:'+otherId,{id:otherId,owner:'org/repo',resource_id:'org/repo'});
 const dup=await register({...input,key:'reg-2',intake_task_id:otherId});assert.equal(dup.status,409);assert.equal((await dup.json() as any).error,'native_already_tracked');
 assert.equal((await register({...input,key:'reg-3',session:nativeId})).status,409);
 assert.equal((p.sql.prepare("SELECT status FROM intakes WHERE id=?").get(otherId) as any).status,'open');
 // The host is told to adopt the session, with the exact identity the exit proof must carry.
 const hb=await beat();
 assert.equal(hb.registered_sessions.length,1);
 const adopt=hb.registered_sessions[0];assert.equal(adopt.session_id,sessionId);assert.equal(adopt.native_id,nativeId);assert.equal(adopt.tag,'sol-analytics-dtc');assert.equal(adopt.workspace,'/work/dtc');
 // The native ends: the host's ordinary verified finish is accepted and arms the end-of-session verifier.
 const exitedAt=Date.now()+1000;
 const finish=await machine.fetch(new Request('https://m.test/api/sessions/'+sessionId+'/finish',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify({
  operation_id:adopt.operation_id,epoch:adopt.epoch,native_id:nativeId,exit_code:0,native_exit_confirmed:true,
  evidence:{source:'aplexer_status',native_identity:{id:nativeId,tag:'sol-analytics-dtc',workspace:'/work/dtc'},containment_empty:true,native_exit:{code:0,exited_at_ms:exitedAt},launcher_state:'registered-finished',native_deadline:{deadline_ms:adopt.runtime_deadline,exceeded:false}}})}));
 assert.ok(finish.status>=200&&finish.status<300,finish.status+' '+await finish.clone().text());
 const ended=p.sql.prepare('SELECT status,final_evidence_json FROM intakes WHERE id=?').get(intakeId) as any;
 const completion=JSON.parse(ended.final_evidence_json).completion;
 assert.equal(completion.controlled,true);assert.equal(completion.verification.state,'pending',ended.final_evidence_json);
 assert.equal(completion.verification.original_session_id,sessionId);
 // Once finished the session is no longer offered for adoption.
 assert.equal((await beat()).registered_sessions,undefined);
 m.sql.close();p.sql.close();
});

test('registration is operator-only and refuses a stale inventory or a session that is not running',async()=>{
 const m=context(),p=context();let machine:MachineDO,project:ProjectDO;
 const control={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,registered:true,route:{id:'x',owner:'org/repo',resource_id:'org/repo'}})})};
 const env:any={CONTROL:control,MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>machine.fetch(request)})},PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>project.fetch(request)})},ACCOUNTS:control,MAILBOXES:control,HUB2_DEV_OPERATOR_TOKEN:token};
 project=new ProjectDO(p.ctx,env);machine=new MachineDO(m.ctx,env);
 const call=(body:any)=>machine.fetch(new Request('https://m.test/_internal/register-native',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:'op',session_id:'s1',project_id:'org/repo',intake_id:'i1',machine_id:'h1',title:'T',acceptance_criteria:['a'],...body})}));
 await machine.fetch(new Request('https://m.test/api/heartbeat',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})}));
 assert.equal((await call({selector:'x'})).status,503,'no inventory yet');
 await inventory(machine,[
  nativeRow({state:'exited',phase:'exited',worker_alive:false}),
  nativeRow({id:'22222222-2222-4333-8444-555555555555',tag:'bare-shell',engine:'shell',agent:null}),
  nativeRow({id:'33333333-2222-4333-8444-555555555555',tag:'bash-shell',engine:'shell',agent:'bash'}),
  nativeRow({id:'44444444-2222-4333-8444-555555555555',tag:'astra-hub-reliability',engine:'shell',agent:'codex'}),
 ]);
 assert.equal(registeredNativeEngine({engine:'shell',agent:null}),null);
 assert.equal(registeredNativeEngine({engine:'shell',agent:'shell'}),null);
 assert.equal(registeredNativeEngine({engine:'shell',agent:'codex'}),'codex');
 assert.equal((await call({selector:'sol-analytics-dtc'})).status,409);
 assert.equal((await (await call({selector:'sol-analytics-dtc'})).json() as any).error,'native_session_not_running');
 assert.equal((await (await call({selector:'bare-shell'})).json() as any).error,'registered_engine_unsupported');
 assert.equal((await (await call({selector:'bash-shell'})).json() as any).error,'registered_engine_unsupported');
 const shellAgent=await call({operation_id:'op-shell-agent',session_id:'s-shell-agent',intake_id:'i-shell-agent',selector:'astra-hub-reliability'});
 assert.equal(shellAgent.status,201,await shellAgent.clone().text());
 const shellAgentBody=await shellAgent.json() as any;
 assert.equal(shellAgentBody.launch.engine,'codex');
 assert.equal(shellAgentBody.launch.registered,true);
 const shellView=await machine.fetch(new Request('https://m.test/api/sessions/s-shell-agent',{headers:{'x-hub2-actor':JSON.stringify(admin)}}));
 assert.equal(shellView.status,200,await shellView.clone().text());
 assert.equal((await shellView.json() as any).session.engine,'codex');
 const denied=await worker.fetch(new Request('https://hub.test/api/sessions/register',{method:'POST',headers:{Authorization:'Bearer wrong',Origin:'https://hub.test','Content-Type':'application/json'},body:'{}'}),env);
 assert.ok([401,403].includes(denied.status));
 m.sql.close();p.sql.close();
});

test('MachineDO.reapInactive and alarm skip registered sessions even when PTY activity is older than SESSION_IDLE_MS',async()=>{
 const m=context(),p=context();let machine:MachineDO,project:ProjectDO;
 const control={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,registered:true,revoked:true,route:{id:'x',owner:'org/repo',resource_id:'org/repo'}})})};
 const projectEvents:Array<{path:string;body:any}>=[];
 const env:any={
  CONTROL:control,
  MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>machine.fetch(request)})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:async(request:Request)=>{projectEvents.push({path:new URL(request.url).pathname,body:await request.json()});return Response.json({ok:true});}})},
  ACCOUNTS:control,MAILBOXES:control,HUB2_DEV_OPERATOR_TOKEN:token,
 };
 project=new ProjectDO(p.ctx,env);machine=new MachineDO(m.ctx,env);
 const now=Date.now(),stalePtyAt=now-SESSION_IDLE_MS-60_000;
 const beat=(nativeSessions:any[]=[])=>machine.fetch(new Request('https://m.test/api/heartbeat',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:nativeSessions})}));
 assert.equal((await beat()).status,200);
 const regNativeId='11111111-2222-4333-8444-555555555555';
 const managedNativeId='22222222-2222-4333-8444-555555555555';
 await inventory(machine,[
  nativeRow({id:regNativeId,tag:'astra-hub-reliability',engine:'shell',agent:'codex',last_activity_ms:stalePtyAt}),
  nativeRow({id:managedNativeId,tag:'task-hub2-s-managed',engine:'codex',agent:'codex',last_activity_ms:stalePtyAt}),
 ]);
 // 1. Register a live session whose PTY last_activity_ms is already older than SESSION_IDLE_MS (6h).
 const regRes=await machine.fetch(new Request('https://m.test/_internal/register-native',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
  operation_id:'op-reg',session_id:'s-registered',project_id:'org/repo',intake_id:'i-reg',machine_id:'h1',
  selector:'astra-hub-reliability',title:'Registered idle session',acceptance_criteria:['stays untouched'],
 })}));
 assert.equal(regRes.status,201,await regRes.clone().text());
 // Also create a normal Hub-launched running session that goes idle past SESSION_IDLE_MS, to prove reaping still works for managed sessions.
 const reserve=await machine.fetch(new Request('https://m.test/_internal/reserve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
  operation_id:'op-managed',dispatch_id:'dispatch-managed',attempt:0,session_id:'s-managed',project_id:'org/repo',
  intake_id:'i-managed',machine_id:'h1',request_digest:'digest-managed',title:'Managed session',acceptance_criteria:['reap when idle'],
  account_id:'codex',launch:{workspace:'/work/dtc',engine:'codex',model:'gpt-6.2-sol',prompt:'work',interactive:false},
 })}));
 assert.equal(reserve.status,201);
 const reserved=await reserve.json() as any;
 assert.equal((await machine.fetch(new Request('https://m.test/_internal/activate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({operation_id:'op-managed',session_id:'s-managed',epoch:reserved.epoch})}))).status,201);
 m.sql.prepare("UPDATE sessions SET state='running',native_id=?,updated_at=? WHERE id='s-managed'").run(managedNativeId,now);
 // Both sessions report PTY activity older than SESSION_IDLE_MS (>6h).
 assert.equal((await beat([
  {session_id:'s-registered',native_id:regNativeId,phase:'running',last_activity_at:stalePtyAt,exit_code:null,containment_empty:false},
  {session_id:'s-managed',native_id:managedNativeId,phase:'running',last_activity_at:stalePtyAt,exit_code:null,containment_empty:false},
 ])).status,200);
 // Dry-run reap lists only the Hub-launched session, never the registered session.
 const dry=await (await machine.fetch(new Request('https://m.test/_internal/reap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:true})}))).json() as any;
 assert.deepEqual(dry.candidates.map((c:any)=>c.session_id),['s-managed']);
 // Alarm -> reapInactive(false) enqueues a reap: stop only for the managed session, never for the registered session.
 await machine.alarm();
 const regStops=m.sql.prepare("SELECT * FROM session_commands WHERE session_id='s-registered'").all();
 assert.deepEqual(regStops,[]);
 const managedStops=m.sql.prepare("SELECT kind,request_key,state FROM session_commands WHERE session_id='s-managed'").all() as any[];
 assert.equal(managedStops.length,1);
 assert.equal(managedStops[0].kind,'stop');
 assert.ok(String(managedStops[0].request_key).startsWith('reap:s-managed:'));
 assert.equal((m.sql.prepare("SELECT state FROM sessions WHERE id='s-registered'").get() as any).state,'running');
 // Even if host liveness goes stale past HOST_INVENTORY_LOST_MS when only the registered session remains running,
 // reapInactive skips it and scheduleNext does not arm a past/overdue alarm loop.
 m.sql.prepare("UPDATE sessions SET state='stopped' WHERE id='s-managed'").run();
 m.sql.prepare("DELETE FROM session_commands WHERE session_id='s-managed'").run();
 const staleHostAt=Date.now()-HOST_INVENTORY_LOST_MS-10_000;
 m.sql.prepare('UPDATE machine_liveness SET observed_at=? WHERE singleton=1').run(staleHostAt);
 m.sql.prepare("UPDATE sessions SET updated_at=? WHERE id='s-registered'").run(staleHostAt);
 (machine as any).db.cache?.clear?.();
 await machine.alarm();
 assert.equal((m.sql.prepare("SELECT state FROM sessions WHERE id='s-registered'").get() as any).state,'running');
 assert.equal(projectEvents.some(e=>e.body?.session_id==='s-registered'),false);
 const nextAlarm=await m.ctx.storage.getAlarm();
 assert.ok(nextAlarm===null||nextAlarm>Date.now(),`expected no overdue alarm for registered session, got ${nextAlarm}`);
 m.sql.close();p.sql.close();
});

test('socket disconnect on a host holding only a registered session still arms the 15-minute host disconnect alert',async()=>{
 const m=context(),p=context();let machine:MachineDO,project:ProjectDO;
 const control={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,registered:true,current:true})})};
 const env:any={CONTROL:control,MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>machine.fetch(request)})},PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:(request:Request)=>project.fetch(request)})},ACCOUNTS:control,MAILBOXES:control,HUB2_DEV_OPERATOR_TOKEN:token};
 const realNow=Date.now;let now=1_800_000_000_000;Date.now=()=>now;
 try{
  project=new ProjectDO(p.ctx,env);machine=new MachineDO(m.ctx,env);
  const liveSocket={readyState:1,close(){this.readyState=3;},send(){},deserializeAttachment:()=>({machine_id:'h1',actor_id:'machine:h1',generation:'1',connected_at:1,connection_id:'c',stop_only:false})};
  m.sockets.push(liveSocket);
  assert.equal((await machine.fetch(new Request('https://m.test/api/heartbeat',{method:'POST',headers:{'x-hub2-actor':JSON.stringify(host),'Content-Type':'application/json'},body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})}))).status,200);
  await inventory(machine,[nativeRow({tag:'astra-hub-reliability',engine:'shell',agent:'codex',last_activity_ms:now-1000})]);
  const regRes=await machine.fetch(new Request('https://m.test/_internal/register-native',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
   operation_id:'op-disc',session_id:'s-disc',project_id:'org/repo',intake_id:'i-disc',machine_id:'h1',
   selector:'astra-hub-reliability',title:'Registered on disconnecting host',acceptance_criteria:['alert on disconnect'],
  })}));
  assert.equal(regRes.status,201);
  // Drain the initial 30s registration deadline while connected: no idle reaper alarm remains armed.
  now+=31_000;
  await machine.alarm();
  assert.equal(await m.ctx.storage.getAlarm(),null,'connected host with only a registered session has no idle reaper alarm');
  // Now the daemon WebSocket drops and no subsequent HTTP heartbeats arrive.
  liveSocket.close();
  await machine.webSocketClose(liveSocket as any,1006,'',false);
  const armed=await m.ctx.storage.getAlarm();
  assert.equal(armed,now+HOST_DISCONNECT_ALERT_MS,'stranded registered session arms 15-minute disconnect check');
  now+=HOST_DISCONNECT_ALERT_MS;
  const realError=console.error,errors:string[]=[];console.error=(...args:unknown[])=>{errors.push(args.map(String).join(' '));};
  try{await machine.alarm();}finally{console.error=realError;}
  const alerts=errors.filter(line=>line.includes('HOST_DISCONNECTED alert='+HOST_ALERT_RECIPIENT));
  assert.equal(alerts.length,1);
  assert.match(alerts[0],/sessions_without_socket/);
  assert.equal((m.sql.prepare("SELECT state FROM sessions WHERE id='s-disc'").get() as any).state,'running');
 }finally{
  Date.now=realNow;
  m.sql.close();p.sql.close();
 }
});
