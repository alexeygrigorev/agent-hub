import './public-native-mail-ci.test.ts';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, readdirSync, writeFileSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import { registerTypeScriptResolveHook } from '../node/compat.ts';
import { DatabaseSync } from 'node:sqlite';
import { Hub2Runtime } from '../node/runtime.ts';
import { ServerSideSocket } from '../node/wire.ts';

class Probe {
  static calls = 0;
  constructor(private ctx: any) {}
  async fetch(request: Request) {
    if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);
    return new Response('ok');
  }
  async alarm() { Probe.calls++; }
}
function fixture(binding='TEST',name='a/long-object-name-with-slashes-and-more-than-sixty-characters-to-preserve-in-full',doClass:any=Probe) {
  const parent=resolve('.local/tmp');mkdirSync(parent,{recursive:true});
  const dataDir=mkdtempSync(join(parent,'alarm-recovery-'));
  const options={classes:{[binding]:doClass},dataDir,env:{},entry:{fetch:(request:Request,env:any)=>env[binding].get(env[binding].idFromName(name)).fetch(request)}};
  return {dataDir,options};
}

test('an alarm armed after the initial empty sweep is delivered',async()=>{
 const f=fixture(),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));
  await (runtime as any).sweepAlarms();
  const before=Probe.calls;
  await runtime.fetch(new Request('https://test/?arm'));
  await (runtime as any).sweepAlarms();
  assert.equal(Probe.calls,before+1);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('restart restores a persisted alarm with its full object identity without a fetch',async()=>{
 const f=fixture();let runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/?arm'));await runtime.dispose();
  const before=Probe.calls;
  runtime=new Hub2Runtime(f.options);
  await (runtime as any).sweepAlarms();
  assert.equal(Probe.calls,before+1);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('legacy project alarms recover from retained project names with hash verification',async()=>{
 const name='owner/project',f=fixture('PROJECTS',name);let runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/?arm'));await runtime.dispose();
  const file=readdirSync(f.dataDir).find(file=>file.endsWith('.sqlite'))!;
  const db=new DatabaseSync(join(f.dataDir,file));
  db.exec('DROP TABLE hub2_identity; CREATE TABLE intakes(project TEXT)');
  db.prepare('INSERT INTO intakes VALUES(?)').run(name);db.close();
  const before=Probe.calls;
  runtime=new Hub2Runtime(f.options);await (runtime as any).sweepAlarms();
  assert.equal(Probe.calls,before+1);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

function sqliteFile(dataDir:string):string {
 const files=readdirSync(dataDir).filter(file=>file.endsWith('.sqlite'));
 assert.equal(files.length,1,'one physical object database');
 return join(dataDir,files[0]);
}
function readSql(dataDir:string,query:string):any {
 const db=new DatabaseSync(sqliteFile(dataDir),{readOnly:true});
 try{return db.prepare(query).get();}finally{db.close();}
}
function dueAt(dataDir:string):number|null {
 return readSql(dataDir,'SELECT due FROM hub2_alarm WHERE singleton=1')?.due??null;
}

for(const pending of ['disconnected','outbox'])test(`real Machine alarm rearms ${pending} work beyond the runtime retry lease`,async(t)=>{
 registerTypeScriptResolveHook();
 const {MachineDO}=await import('../src/machine-do.ts');
 let now=Date.now();t.mock.method(Date,'now',()=>now);
 const name='machine-reaper-rearm-'+pending,f=fixture('MACHINES',name,MachineDO);
 f.options.env={CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({authorized:true,revoked:true})})},
  PROJECTS:{idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({error:'synthetic_retry'},{status:503})})}};
 const runtime=new Hub2Runtime(f.options);
 try{
  const actor={id:'machine:'+name,kind:'machine',resource_id:name,generation:'1',scopes:['machine:heartbeat','session:report']};
  const beat=await runtime.fetch(new Request('https://test/api/heartbeat',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},
   body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})}));
  assert.equal(beat.status,200,await beat.clone().text());
  const container=runtime.containerOf('MACHINES',name)!,machine=(container as any).instance,storage=machine.ctx.storage;
  if(pending==='outbox')machine.db.run(`INSERT INTO machine_outbox(id,kind,operation_id,project_id,payload_json,state,attempt,next_action_at,created_at,updated_at)
   VALUES('retry-fixture','started','op-fixture','project-fixture','{}','pending',0,?,?,?)`,now-1,now,now);
  await storage.setAlarm(now-1);
  await container.pollAlarm(now);
  const next=dueAt(f.dataDir);
  assert.equal(typeof next,'number','successful handler must retain its own next alarm');
  assert(Number(next)>now);
  if(pending==='outbox'){
   const row=machine.db.one("SELECT attempt,next_action_at FROM machine_outbox WHERE id='retry-fixture'");
   assert.equal(row.attempt,1);assert.equal(next,row.next_action_at,'outbox retry owns its wake even at the runtime retry timestamp');
  }else assert(Number(next)>now+1000,'disconnected-host deadline replaces the short runtime lease');
  await runtime.dispose();
  const restarted=new Hub2Runtime(f.options);
  try{assert.equal(dueAt(f.dataDir),next,'rearmed Machine wake survives restart');}finally{await restarted.dispose();}
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('a concurrent rearm while the retry write resolves survives successful delivery',async()=>{
 let storage:any,deliveries=0;
 class Concurrent {
  constructor(ctx:any){storage=ctx.storage;}
  async fetch(){await storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){deliveries++;}
 }
 const f=fixture('TEST','concurrent-rearm',Concurrent),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));
  const wanted=Date.now()+120_000,original=storage.setAlarm.bind(storage);
  let inject=true;
  storage.setAlarm=async(at:number)=>{
   await original(at);
   if(inject){inject=false;await original(wanted);}
  };
  await (runtime as any).sweepAlarms();
  assert.equal(deliveries,1);
  assert.equal(dueAt(f.dataDir),wanted,'the newer request owns its wake');
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

for(const phase of ['initial-read','failure-read'])test(`concurrent rearm during ${phase} is preserved`,async()=>{
 let storage:any,deliveries=0;
 class Concurrent {
  constructor(ctx:any){storage=ctx.storage;}
  async fetch(){await storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){deliveries++;await storage.deleteAlarm();throw new Error('retry after clear');}
 }
 const f=fixture('TEST',phase,Concurrent),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));
  const wanted=Date.now()+120_000,original=storage.getAlarm.bind(storage);
  let reads=0;
  storage.getAlarm=async()=>{
   const due=await original();
   if(++reads===(phase==='initial-read'?1:2))await storage.setAlarm(wanted);
   return due;
  };
  await (runtime as any).sweepAlarms().catch(()=>{});
  assert.equal(deliveries,phase==='initial-read'?0:1);
  assert.equal(dueAt(f.dataDir),wanted,'read continuation cannot overwrite a newer wake');
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

for(const binding of ['PROJECTS','MAILBOXES','MACHINES'])test(`unknown legacy ${binding} alarm uses the existing file and later binds the exact canonical name`,async()=>{
 let constructions=0,deliveries=0;
 class Legacy {
  constructor(private ctx:any){constructions++;assert.equal(ctx.id,undefined,'never guess object identity');}
  async fetch(request:Request){if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){deliveries++;await this.ctx.storage.put('delivered',deliveries);}
 }
 const name='owner/long/legacy-name-with-slashes-'+ 'x'.repeat(90),f=fixture(binding,name,Legacy);
 let runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/?arm'));await runtime.dispose();
  const file=sqliteFile(f.dataDir),db=new DatabaseSync(file);db.exec('DROP TABLE hub2_identity');db.close();
  constructions=0;
  runtime=new Hub2Runtime(f.options);
  assert.equal(runtime.containerOf(binding,name)!==undefined,true,'recovered physical container before canonical access');
  await (runtime as any).sweepAlarms(); // no initial fetch, no intakes/machines name rows
  assert.equal(deliveries,1);assert.equal(constructions,1);
  assert.equal(readSql(f.dataDir,"SELECT name FROM sqlite_master WHERE name='hub2_identity'"),undefined,'unknown full name must not be guessed');
  const original=runtime.containerOf(binding,name);
  await runtime.fetch(new Request('https://test/'));
  assert.equal(runtime.containerOf(binding,name),original,'canonical namespace reuses restored instance');
  assert.equal(constructions,1);
  assert.deepEqual({...readSql(f.dataDir,'SELECT binding,name FROM hub2_identity')},{binding,name});
  await (runtime as any).sweepAlarms();assert.equal(deliveries,1,'one wake, one delivery');
  assert.equal(readSql(f.dataDir,"SELECT v FROM hub2_kv WHERE k='delivered'")?.v,'1');
  assert.equal(sqliteFile(f.dataDir),file);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('a throwing handler leaves a durable future retry that survives restart',async(t)=>{
 t.mock.method(console,'error',()=>{});
 let calls=0,fail=true;
 class Retry {
  constructor(private ctx:any){}
  async fetch(){await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){calls++;if(fail)throw new Error('synthetic delivery failure');}
 }
 const f=fixture('TEST','retry',Retry);let runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));
  const before=Date.now();await (runtime as any).sweepAlarms();
  const retry=dueAt(f.dataDir)!;assert.ok(retry>=before+1000);assert.equal(calls,1);
  await (runtime as any).sweepAlarms();assert.equal(calls,1,'no immediate retry loop');
  await runtime.dispose();fail=false;runtime=new Hub2Runtime(f.options);
  const container=runtime.containerOf('TEST','retry')!;
  await container.pollAlarm(retry-1);assert.equal(calls,1);
  await container.pollAlarm(retry);assert.equal(calls,2);assert.equal(dueAt(f.dataDir),null);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('process exit inside delivery cannot erase the already persisted retry lease',{timeout:15000},async()=>{
 const f=fixture('TEST','crash-during-alarm');let runtime:Hub2Runtime|undefined;
 try{
  const child=join(f.dataDir,'crash-child.mjs');
  writeFileSync(child,`import {Hub2Runtime} from ${JSON.stringify(pathToFileURL(resolve('hub2/node/runtime.ts')).href)};
   class Crash {
    constructor(ctx){this.ctx=ctx;}
    async fetch(){await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
    async alarm(){
     if(!(await this.ctx.storage.getAlarm()>Date.now()))throw new Error('retry not persisted before handler');
     await this.ctx.storage.put('handler_entered',true);process.exit(23);
    }
   }
   const runtime=new Hub2Runtime({classes:{TEST:Crash},dataDir:${JSON.stringify(f.dataDir)},env:{},entry:{fetch:(r,e)=>e.TEST.get(e.TEST.idFromName('crash-during-alarm')).fetch(r)}});
   await runtime.fetch(new Request('https://test/'));await runtime.containerOf('TEST','crash-during-alarm').pollAlarm(Date.now());
   process.exit(99);
  `);
  const result=spawnSync(process.execPath,['--experimental-transform-types',child],{encoding:'utf8',timeout:120_000});
  assert.equal(result.error,undefined);assert.equal(result.signal,null);assert.equal(result.status,23,result.stderr);
  assert.equal(readSql(f.dataDir,"SELECT v FROM hub2_kv WHERE k='handler_entered'")?.v,'true');
  const retry=dueAt(f.dataDir);assert.equal(typeof retry,'number');
  const before=Probe.calls;runtime=new Hub2Runtime(f.options);
  const container=runtime.containerOf('TEST','crash-during-alarm')!;
  await container.pollAlarm(retry!-1);assert.equal(Probe.calls,before);
  await container.pollAlarm(retry!);assert.equal(Probe.calls,before+1);assert.equal(dueAt(f.dataDir),null);
 }finally{await runtime?.dispose();rmSync(f.dataDir,{recursive:true});}
});

for(const outcome of ['success','failure'])for(const rearm of ['future','same-retry'])test(`${outcome} preserves a handler's ${rearm} rearm`,async(t)=>{
 t.mock.method(console,'error',()=>{});
 let calls=0,chosen=0;
 class Rearm {
  constructor(private ctx:any){}
  async fetch(){await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){calls++;const lease=await this.ctx.storage.getAlarm();chosen=rearm==='same-retry'?lease:lease+12345;await this.ctx.storage.setAlarm(chosen);if(outcome==='failure')throw new Error('synthetic');}
 }
 const f=fixture('TEST','rearm',Rearm),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));await (runtime as any).sweepAlarms();
  assert.equal(calls,1);assert.equal(dueAt(f.dataDir),chosen,'callback rearm must win even at the identical retry timestamp');
  await runtime.containerOf('TEST','rearm')!.pollAlarm(chosen-1);assert.equal(calls,1);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('failures back off to the bounded cap, and a successful delivery resets the counter',async(t)=>{
 t.mock.method(console,'error',()=>{});
 let now=Date.now(),calls=0,fail=true;
 t.mock.method(Date,'now',()=>now);
 class Backoff {
  constructor(private ctx:any){}
  async fetch(){await this.ctx.storage.setAlarm(now-1);return new Response('ok');}
  async alarm(){calls++;if(fail)throw new Error('synthetic');}
 }
 const f=fixture('TEST','backoff',Backoff),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));const container=runtime.containerOf('TEST','backoff')!;
  for(const delay of [1000,2000,4000,8000,16000,32000,60000,60000]){
   await container.pollAlarm(now);assert.equal(dueAt(f.dataDir),now+delay);
   const count=calls;await container.pollAlarm(now);assert.equal(calls,count,'no hot loop');now+=delay;
  }
  fail=false;await container.pollAlarm(now);assert.equal(dueAt(f.dataDir),null);
  const successful=calls;await container.pollAlarm(now);assert.equal(calls,successful,'cleared success is not redelivered');
  await runtime.fetch(new Request('https://test/'));fail=true;await container.pollAlarm(now);
  assert.equal(dueAt(f.dataDir),now+1000,'success resets exponential retry delay');
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('real AccountDO encrypted credentials keep their historical AAD across restart',async()=>{
 registerTypeScriptResolveHook();
 const {AccountDO}=await import('../src/account-do.ts');
 const {credentialKey,openCredential}=await import('../src/credential-crypto.ts');
 const key='ab'.repeat(32),f=fixture('ACCOUNTS','provider/account-with-full-canonical-name',AccountDO);
 f.options.env={HUB2_CREDENTIAL_KEY:key};let runtime=new Hub2Runtime(f.options);
 const files={'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-access',refresh_token:'synthetic-refresh'}})};
 try{
  await runtime.fetch(new Request('https://test/_metrics'));
  let instance=(runtime.containerOf('ACCOUNTS','provider/account-with-full-canonical-name') as any).instance;
  assert.equal(instance.ctx.id,undefined);
  const sealed=await instance.seal(files,'codex',1);
  instance.db.run('INSERT INTO credentials(id,generation,sealed) VALUES(1,?,?)',1,sealed);
  const envelope=JSON.parse(sealed),aad=new TextEncoder().encode(JSON.stringify(['test-account','codex',1]));
  const plain=await openCredential(await credentialKey(key),new Uint8Array(envelope.iv),new Uint8Array(envelope.data),aad);
  assert.deepEqual(JSON.parse(new TextDecoder().decode(plain)),files,'ciphertext uses the prior test-account AAD');
  await instance.ctx.storage.setAlarm(Date.now()+60000);
  await runtime.dispose();runtime=new Hub2Runtime(f.options);
  assert.ok(runtime.containerOf('ACCOUNTS','provider/account-with-full-canonical-name'),'persisted alarm restores the account container before any fetch');
  await runtime.containerOf('ACCOUNTS','provider/account-with-full-canonical-name')!.pollAlarm(0);
  instance=(runtime.containerOf('ACCOUNTS','provider/account-with-full-canonical-name') as any).instance;
  const stored=instance.db.one('SELECT generation,sealed FROM credentials WHERE id=1');
  assert.equal(stored.generation,1);assert.equal(stored.sealed,sealed);
  assert.equal(instance.ctx.id,undefined);assert.deepEqual(await instance.unseal(stored.sealed,'codex',stored.generation),files);
  await runtime.fetch(new Request('https://test/_metrics'));
  assert.equal((runtime.containerOf('ACCOUNTS','provider/account-with-full-canonical-name') as any).instance,instance,'canonical fetch reuses the recovered account');
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

// Actual Node runtime/ServerSideSocket abstraction; no listening server/network.
test('runtime accepted websocket is open only after registry and delivery hooks exist',async()=>{
 let accepted!:ServerSideSocket,ctx:any,seenMessage:unknown,seenError:unknown,closes=0;
 class InspectSocket extends ServerSideSocket {
  override accept(){
   assert.ok(ctx.getWebSockets('hub2:owned').includes(this));
   assert.equal(typeof this.__deliver?.message,'function');
   assert.equal(typeof this.__deliver?.closed,'function');
   assert.equal(typeof this.__deliver?.error,'function');
   super.accept();
  }
 }
 class SocketProbe {
  constructor(state:any){ctx=state;}
  fetch(){accepted=new InspectSocket();ctx.acceptWebSocket(accepted,['hub2:owned']);return new Response('ok');}
  webSocketMessage(socket:unknown,message:unknown){assert.equal(socket,accepted);seenMessage=message;}
  webSocketError(socket:unknown,error:unknown){assert.equal(socket,accepted);seenError=error;}
  webSocketClose(socket:unknown){assert.equal(socket,accepted);closes++;}
 }
 const f=fixture('TEST','socket-accepted-state',SocketProbe),runtime=new Hub2Runtime(f.options);
 try{
  await runtime.fetch(new Request('https://test/'));
  assert.equal(accepted.readyState,1,'ctx acceptance opens before bindWire, not after101');
  accepted.__deliver!.message('owned-message');assert.equal(seenMessage,'owned-message');
  const error=new Error('synthetic');accepted.__deliver!.error(error);assert.equal(seenError,error);
  accepted.wireClosed();assert.equal(accepted.readyState,3);
  assert.deepEqual(ctx.getWebSockets('hub2:owned'),[]);assert.equal(closes,1);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('runtime prewire pending replay queues on initial acceptance and reconnect',async()=>{
 let accepted!:ServerSideSocket,ctx:any;const all:ServerSideSocket[]=[];
 class ReplayProbe {
  constructor(state:any){ctx=state;}
  fetch(){
   for(const old of ctx.getWebSockets('hub2:owned'))old.close(1000,'superseded');
   accepted=new ServerSideSocket();accepted.serializeAttachment({authorized:true,owner:'owned'});
   ctx.acceptWebSocket(accepted,['hub2:owned']);all.push(accepted);
   accepted.send('resync');
   // MachineDO's authorized current-socket selection also requires OPEN here,
   // inside fetch BEFORE its101 response can cause server.ts bindWire.
   const current=ctx.getWebSockets('hub2:owned').filter((s:ServerSideSocket)=>s.readyState===1);
   if(current.length===1&&current[0]===accepted&&(accepted.deserializeAttachment() as {authorized:boolean}).authorized)
    accepted.send('pending-owned-mail');
   return new Response('upgrade-shaped fixture');
  }
 }
 const f=fixture('TEST','socket-prewire-replay',ReplayProbe),runtime=new Hub2Runtime(f.options);
 try{
  for(let connection=0;connection<2;connection++){
   await runtime.fetch(new Request('https://test/'));
   const sent:string[]=[],closed:unknown[]=[];
   assert.deepEqual(sent,[],'handler sends are queued before any wire exists');
   accepted.bindWire({send:data=>sent.push(String(data)),close:(...args)=>closed.push(args)});
   assert.deepEqual(sent,['resync','pending-owned-mail'],'initial pending frame queued before handler return');
   assert.deepEqual(closed,[]);
   accepted.send('live-owned-mail');assert.deepEqual(sent,['resync','pending-owned-mail','live-owned-mail']);
   if(connection===1)assert.equal(all[0].readyState,2,'superseded connection stays excluded from OPEN selection');
  }
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('runtime refused websocket never enters accepted registry or sends pending data',async()=>{
 let candidate!:ServerSideSocket,ctx:any;
 class RefusedProbe {
  constructor(state:any){ctx=state;}
  fetch(){candidate=new ServerSideSocket();return new Response('forbidden',{status:403});}
 }
 const f=fixture('TEST','socket-refused-upgrade',RefusedProbe),runtime=new Hub2Runtime(f.options);
 try{
  assert.equal((await runtime.fetch(new Request('https://test/'))).status,403);
  assert.equal(candidate.readyState,0);assert.equal(candidate.__deliver,undefined);
  assert.deepEqual(ctx.getWebSockets(),[]);
  const sent:unknown[]=[];candidate.bindWire({send:value=>sent.push(value),close:()=>{}});
  assert.deepEqual(sent,[],'no pending frame from an unaccepted handler path');
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

function busy(ms:number){const end=performance.now()+ms;while(performance.now()<end){/* synchronous SQLite-like stretch */}}

test('the alarm sweep yields to I/O between objects so health is never queued behind every due alarm',async()=>{
 class Heavy{constructor(private ctx:any){}
  async fetch(request:Request){if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){busy(60);}}
 const parent=resolve('.local/tmp');mkdirSync(parent,{recursive:true});
 const dataDir=mkdtempSync(join(parent,'alarm-yield-'));
 const runtime=new Hub2Runtime({classes:{HEAVY:Heavy as any},dataDir,env:{},entry:{fetch:(request:Request,env:any)=>env.HEAVY.get(env.HEAVY.idFromName(new URL(request.url).pathname)).fetch(request)}});
 try{
  for(let i=0;i<10;i++)await runtime.fetch(new Request(`https://test/o${i}?arm`));
  const began=performance.now();let servedAfter=-1;
  setTimeout(()=>{servedAfter=performance.now()-began;},0);
  await (runtime as any).sweepAlarms();
  const total=performance.now()-began;
  assert.ok(total>=550,`sweep ran every alarm (${total}ms)`);
  assert.ok(servedAfter>=0&&servedAfter<total/3,`timer served after ${servedAfter}ms of a ${total}ms sweep`);
 }finally{await runtime.dispose();rmSync(dataDir,{recursive:true});}
});

test('cross-object fetches inside one alarm yield to the event loop',async()=>{
 class Leaf{async fetch(){busy(20);return new Response('ok');}}
 class Fan{constructor(private ctx:any,private env:any){}
  async fetch(request:Request){if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){for(let i=0;i<20;i++)await this.env.LEAF.get(this.env.LEAF.idFromName(`l${i%3}`)).fetch('https://leaf/');}}
 const parent=resolve('.local/tmp');mkdirSync(parent,{recursive:true});
 const dataDir=mkdtempSync(join(parent,'alarm-fanout-'));
 const runtime=new Hub2Runtime({classes:{FAN:Fan as any,LEAF:Leaf as any},dataDir,env:{},entry:{fetch:(request:Request,env:any)=>env.FAN.get(env.FAN.idFromName('f')).fetch(request)}});
 try{
  await runtime.fetch(new Request('https://test/?arm'));
  const began=performance.now();let servedAfter=-1;
  setTimeout(()=>{servedAfter=performance.now()-began;},0);
  await (runtime as any).sweepAlarms();
  const total=performance.now()-began;
  assert.ok(total>=380,`alarm fanned out (${total}ms)`);
  assert.ok(servedAfter>=0&&servedAfter<total/2,`timer served after ${servedAfter}ms of a ${total}ms alarm`);
 }finally{await runtime.dispose();rmSync(dataDir,{recursive:true});}
});

test('interval ticks never stack a second sweep while one is in flight; explicit sweeps queue after it',async()=>{
 const f=fixture();const runtime=new Hub2Runtime(f.options) as any;
 try{
  let active=0,peak=0,passes=0;const original=runtime.sweepOnce.bind(runtime);
  runtime.sweepOnce=async()=>{active++;peak=Math.max(peak,active);passes++;await new Promise(done=>setTimeout(done,30));await original();active--;};
  runtime.tick();runtime.tick();runtime.tick();
  await runtime.sweepAlarms();
  assert.equal(peak,1);
  assert.equal(passes,2);
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('MachineDO scheduleNext deadline reads use indexes instead of walking every session row',async()=>{
 registerTypeScriptResolveHook();
 const {MachineDO}=await import('../src/machine-do.ts');
 const name='machine-read-path-indexes',f=fixture('MACHINES',name,MachineDO);
 const runtime=new Hub2Runtime(f.options);
 try{
  const actor={id:'machine:'+name,kind:'machine',resource_id:name,generation:'1',scopes:['machine:heartbeat']};
  const beat=await runtime.fetch(new Request('https://test/api/heartbeat',{method:'POST',headers:{'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)},
   body:JSON.stringify({labels:[],engines:['codex'],capabilities:['headless'],native_sessions:[]})}));
  assert.equal(beat.status,200,await beat.clone().text());
  const db=new DatabaseSync(sqliteFile(f.dataDir),{readOnly:true});
  try{
   const plan=(query:string)=>(db.prepare('EXPLAIN QUERY PLAN '+query).all() as Array<{detail:string}>).map(row=>row.detail).join(' | ');
   const running=plan("SELECT MIN(updated_at) FROM sessions WHERE state='running' AND native_id IS NOT NULL");
   assert.match(running,/machine_session_state_native/,running);
   const stops=plan("SELECT MIN(created_at+60000) FROM session_commands WHERE kind='stop' AND state='pending'");
   assert.match(stops,/command_kind_state/,stops);
   const acked=plan("SELECT result_json FROM session_commands WHERE session_id='s' AND machine_id='m' AND epoch=1 AND kind='stop' AND state='acked' ORDER BY created_at DESC LIMIT 1");
   assert.match(acked,/command_session_stop/,acked);
   const offers=plan("SELECT * FROM sessions WHERE machine_id='m' AND state IN ('offered','claimed') AND (state='claimed' OR offer_expires_at>1) ORDER BY created_at,id LIMIT 10");
   assert.match(offers,/machine_session_offer \(machine_id=\? AND state=\?\)/,offers);
  }finally{db.close();}
 }finally{await runtime.dispose();rmSync(f.dataDir,{recursive:true});}
});

test('an alarm that never settles does not stop other objects alarms in later sweeps',async()=>{
 let delivered=0;
 class Hang{constructor(private ctx:any){}
  async fetch(request:Request){if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){await new Promise(()=>{});}}
 class Ok{constructor(private ctx:any){}
  async fetch(request:Request){if(new URL(request.url).searchParams.has('arm'))await this.ctx.storage.setAlarm(Date.now()-1);return new Response('ok');}
  async alarm(){delivered++;}}
 const parent=resolve('.local/tmp');mkdirSync(parent,{recursive:true});
 const dataDir=mkdtempSync(join(parent,'alarm-hang-'));
 const runtime=new Hub2Runtime({classes:{HANG:Hang as any,OK:Ok as any},dataDir,env:{},entry:{fetch:(request:Request,env:any)=>{const b=new URL(request.url).pathname.slice(1).toUpperCase();return env[b].get(env[b].idFromName('x')).fetch(request);}}}) as any;
 runtime.alarmWaitMs=50;
 try{
  await runtime.fetch(new Request('https://test/hang?arm'));
  await runtime.fetch(new Request('https://test/ok?arm'));
  await runtime.sweepAlarms();
  assert.equal(delivered,1);
  await runtime.fetch(new Request('https://test/ok?arm'));
  await runtime.sweepAlarms();
  assert.equal(delivered,2);
 }finally{runtime.alarmWaitMs=0;await runtime.dispose();rmSync(dataDir,{recursive:true});}
});
