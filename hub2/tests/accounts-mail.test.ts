import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { AccountDO as ActualAccountDO } from '../src/account-do';
function semanticEnv(env:any={}){return env;}
class AccountDO extends ActualAccountDO { constructor(ctx:any,env:any={}){super(ctx,semanticEnv(env));} }
import { MachineDO } from '../src/machine-do';
import { ControlDO } from '../src/control-do';
import { MailboxDO as ActualMailboxDO } from '../src/mailbox-do';
class MailboxDO extends ActualMailboxDO { constructor(ctx:any,env:any){super(ctx,semanticEnv(env));} }

// Native SQLite semantics only, not a Cloudflare row-cost measurement. The
// local cursor supplies result-row/changed-row counts so guarded code paths can
// run; native workerd owns all Cloudflare billing/cost assertions.
function state() {
 const database=new DatabaseSync(':memory:');
 const ctx:any={storage:{sql:{exec(query:string,...args:unknown[]){
  const statement=database.prepare(query);let rows:unknown[]=[],rowsRead=0,rowsWritten=0;
  if(statement.columns().length){rows=statement.all(...args as any);rowsRead=rows.length;}
  else{const result=statement.run(...args as any);rowsWritten=Number(result.changes);}
  return {toArray:()=>rows,rowsRead,rowsWritten};
 }},transactionSync<T>(fn:()=>T):T{database.exec('BEGIN');try{const result=fn();database.exec('COMMIT');return result;}catch(e){database.exec('ROLLBACK');throw e;}},
 async setAlarm(at:number){ctx.alarm=at;},async deleteAlarm(){ctx.alarm=null;},},blockConcurrencyWhile(fn:()=>unknown){return Promise.resolve(fn());},alarm:null};
 return {ctx,database};
}
const admin={id:'human:test',kind:'operator',scopes:['operator:admin']};
function request(path:string,method='GET',body?:unknown,actor:unknown=admin,mailbox?:string){
 const headers:Record<string,string>={'Content-Type':'application/json','x-hub2-actor':JSON.stringify(actor)};
 if(mailbox)headers['x-hub2-mailbox']=mailbox;
 if((actor as any)?.kind==='machine')headers['x-hub2-delivery-session']='session-test';
 if(path.startsWith('/api/messages/')&&method==='POST'&&body&&typeof body==='object'){body={epoch:1,...body as object};if(path.endsWith('/readdress'))body={key:'test-readdress-'+(body as any).recipient,...body as object};}
 return new Request('https://hub2.test'+path,{method,headers,...(body===undefined?{}:{body:JSON.stringify(body)})});
}
// Raw SQL below only forces synthetic clocks/corruption; production mutations use APIs.
const clearFixtureCache=(core:any)=>core.db.cache.clear();
async function data(r:Response){return await r.json() as any;}
async function configuredAccount(){
 const s=state(),account=new AccountDO(s.ctx);
 assert.equal((await account.fetch(request('/api/account','PATCH',{provider:'synthetic',enabled:true,min_remaining:10}))).status,200);
 return {...s,account};
}
async function quota(account:AccountDO){return account.fetch(request('/api/account/quota','PUT',{remaining:80,captured_at:Date.now(),valid_until:Date.now()+60000,source:'synthetic-test'}));}
test('account has no session reservation API or occupied-slot state',async()=>{
 const {account,database}=await configuredAccount();
 assert.equal((await account.fetch(request('/api/account/reserve','POST',{operation_id:'op',session_id:'s',machine_id:'m',epoch:1,request_digest:'d'}))).status,404);
 assert.equal((await account.fetch(request('/api/account/confirm','POST',{operation_id:'op',epoch:1}))).status,404);
 assert.equal((await account.fetch(request('/api/account/start','POST',{operation_id:'op',epoch:1}))).status,404);
 assert.equal((await account.fetch(request('/_internal/release','POST',{operation_id:'op',epoch:1}))).status,404);
 const view=await data(await account.fetch(request('/api/account','PATCH',{provider:'synthetic',enabled:true,min_remaining:10})));
 assert.equal('occupied' in view.account,false);assert.equal('capacity' in view.account,false);
 const columns=database.prepare('PRAGMA table_info(account)').all().map((row:any)=>row.name);
 assert.equal(columns.includes('occupied'),false);assert.equal(columns.includes('capacity'),false);
 assert.equal(database.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name='reservations'").get(),undefined);
 assert.equal((await quota(account)).status,200);
 assert.equal((await account.fetch(request('/api/account/quota','PUT',{remaining:null,captured_at:Date.now(),valid_until:Date.now()+1000,source:'test'}))).status,400);
 assert.equal((await account.fetch(request('/api/account/resets','PUT',{id:'r1',expires_at:Date.now()+10000,available:true,source:'test'},{id:'bad',scopes:[]}))).status,403);
});
test('version-one account slot schema is dropped during upgrade',()=>{
 const s=state();
 s.database.exec("CREATE TABLE hub2_schema(singleton INTEGER PRIMARY KEY,version INTEGER NOT NULL); INSERT INTO hub2_schema VALUES(1,1); CREATE TABLE account(id INTEGER PRIMARY KEY,provider TEXT NOT NULL,enabled INTEGER NOT NULL,capacity INTEGER NOT NULL,occupied INTEGER NOT NULL DEFAULT 0,min_remaining REAL NOT NULL DEFAULT 0); CREATE TABLE reservations(operation_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,machine_id TEXT NOT NULL,epoch INTEGER NOT NULL,digest TEXT NOT NULL,state TEXT NOT NULL,expires_at INTEGER NOT NULL,released_at INTEGER) WITHOUT ROWID;");
 new AccountDO(s.ctx);
 const columns=s.database.prepare('PRAGMA table_info(account)').all().map((row:any)=>row.name);
 assert.equal(columns.includes('capacity'),false);assert.equal(columns.includes('occupied'),false);
 assert.equal(s.database.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name='reservations'").get(),undefined);
 assert.equal((s.database.prepare('SELECT version FROM hub2_schema WHERE singleton=1').get() as any).version,2);
});
function mailboxes(){
 const flags={blockReceipts:false,blockDirectory:false,blockMachine:false,failWakeAfterEffect:false,afterRecipient:undefined as undefined|(()=>Promise<void>)};
 const controlEnv:any=semanticEnv({}),controlState=state();let control=new ControlDO(controlState.ctx,controlEnv);
 controlState.database.prepare('INSERT INTO object_routes(kind,id,owner,resource_id,epoch,digest,participants_json) VALUES(?,?,?,?,?,?,?)').run('session','session-test','h1','task-test',1,'synthetic-fixture','[]');
 controlState.database.prepare('INSERT INTO actor_directory(id,kind,enabled) VALUES(?,?,1)').run('session:session-test','session');
 for(const name of ['a','b','c','d','e'])controlState.database.prepare('INSERT INTO named_agents(id,display_name,forward_session,enabled) VALUES(?,?,?,1)').run('agent:'+name,name,'session-test');clearFixtureCache(control);
 const nativeCalls:any[]=[];const nativeFetch=async(r:Request)=>{const b=await r.json();nativeCalls.push({path:new URL(r.url).pathname,body:b});return flags.blockMachine?Response.json({},{status:503}):Response.json({queued:true,acked:new URL(r.url).pathname.endsWith('mail-ack'),cancelled:new URL(r.url).pathname.endsWith('mail-cancel'),state:'pending',message_id:b.message_id,epoch:b.epoch,operation_id:b.operation_id});};
 const stores=new Map<string,ReturnType<typeof state>>(),shared=state();let box:MailboxDO;
 const env:any={MACHINES:{idFromName:(id:string)=>id,get:()=>({fetch:nativeFetch})},CONTROL:{idFromName:(id:string)=>id,get:()=>({fetch:async(r:Request)=>{const path=new URL(r.url).pathname;if(flags.blockDirectory&&path==='/_routes/register')return new Response('{}',{status:503});const response=await control.fetch(r);if(path==='/_recipient'&&flags.afterRecipient){const hook=flags.afterRecipient;flags.afterRecipient=undefined;await hook();}return response;}})},MAILBOXES:{idFromName:(id:string)=>id,get:(id:string)=>({fetch:async(r:Request)=>{const path=new URL(r.url).pathname;if(flags.blockReceipts&&path==='/_receipt')return new Response('{}',{status:503});const response=await get(id).fetch(r);if(flags.failWakeAfterEffect&&path==='/_resume-native'){flags.failWakeAfterEffect=false;return new Response('{}',{status:503});}return response;}})}};
 Object.assign(controlEnv,env);
 box=new MailboxDO(shared.ctx,env);for(const id of ['global','agent:a','agent:b','agent:c','agent:d','agent:e'])stores.set(id,shared);
 function get(id:string){stores.set(id,shared);return box;}
 const fetch=(owner:string,path:string,method='GET',body?:unknown,actor:any={id:owner,kind:'agent',scopes:[]})=>get(owner).fetch(request(path,method,body,actor,owner));
 const restart=(_id:string)=>box=new MailboxDO(shared.ctx,env);
 return {get,fetch,stores,flags,restart,get control(){return control;},restartControl:()=>control=new ControlDO(controlState.ctx,controlEnv),controlState,nativeCalls};
}
async function nativeDelivered(m:ReturnType<typeof mailboxes>,owner:string,id:string,epoch=1){
 const actor={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery',`mailbox:${owner}`]},operation='native:'+id+':'+epoch;
 const claim=await data(await m.fetch(owner,`/api/messages/${id}/delivered`,'POST',{phase:'claim',epoch,operation_id:operation},actor));
 return m.fetch(owner,`/api/messages/${id}/delivered`,'POST',{phase:'receipt',epoch,operation_id:operation,claim_id:claim.claim_id,native_receipt:{provider:'aplexer',message_id:'native:'+id+':'+epoch,session_id:'session-test',recipient:owner}},actor);
}
test('sender key dedup is global across recipients and unauthorized inbox access refuses',async()=>{
 const m=mailboxes(),body={recipient:'agent:b',body:'synthetic body',key:'k1'};
 const first=await data(await m.fetch('agent:a','/api/messages','POST',body));
 const again=await data(await m.fetch('agent:a','/api/messages','POST',body));assert.equal(first.message.id,again.message.id);
 assert.equal((await m.fetch('agent:a','/api/messages','POST',{...body,recipient:'agent:c'})).status,409);
 const inbox=await data(await m.fetch('agent:b','/api/messages'));assert.equal(inbox.items.length,1);
 assert.equal((await m.fetch('agent:b','/api/messages','GET',undefined,{id:'agent:e',kind:'agent',scopes:[]})).status,403);
 const metric=await data(await m.get('agent:a').fetch(request('/_metrics')));assert.equal(metric.counts.measurement_valid,true,'local result/changes instrumentation supports semantic execution only');
});
test('readdress fences the previous recipient and epoch while preserving the sender key replay',async()=>{
 const m=mailboxes(),body={recipient:'agent:b',body:'synthetic',key:'k2'},original=(await data(await m.fetch('agent:a','/api/messages','POST',body))).message;
 const changed=await data(await m.fetch('agent:a','/api/messages/'+original.id+'/readdress','POST',{recipient:'agent:c'},admin));assert.equal(changed.message.epoch,2);
 assert.equal((await data(await m.fetch('agent:b','/api/messages'))).items.length,0);assert.equal((await data(await m.fetch('agent:c','/api/messages'))).items.length,1);
 assert.equal((await m.fetch('agent:b','/api/messages/'+original.id+'/read','POST',{epoch:1})).status,404);
 assert.equal((await m.fetch('agent:c','/api/messages/'+original.id+'/read','POST',{epoch:1})).status,409);
 const replay=await data(await m.fetch('agent:a','/api/messages','POST',body));assert.equal(replay.message.id,original.id);assert.equal(replay.message.recipient,'agent:c');
});

test('native delivery fences readdress, read/ack receipts are idempotent, reply participants are enforced',async()=>{
 const m=mailboxes();const parent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'hello',key:'parent'}))).message;
 assert.equal((await nativeDelivered(m,'agent:b',parent.id)).status,200);
 const result=await data(await m.fetch('agent:a',`/api/messages/${parent.id}/readdress`,'POST',{recipient:'agent:c'},admin));assert.equal(result.message.recipient,'agent:b');
 assert.equal((await m.fetch('agent:b',`/api/messages/${parent.id}/read`,'POST',{})).status,200);
 assert.equal((await m.fetch('agent:b',`/api/messages/${parent.id}/ack`,'POST',{})).status,200);
 assert.equal((await m.fetch('agent:b',`/api/messages/${parent.id}/ack`,'POST',{})).status,200);
 const reply=await data(await m.fetch('agent:b','/api/messages','POST',{recipient:'agent:a',body:'reply',key:'reply',reply_to:parent.id,parent_sender:'agent:a'}));assert.equal(reply.message.thread_id,parent.thread_id);
 assert.equal((await m.fetch('agent:c','/api/messages','POST',{recipient:'agent:a',body:'intrusion',key:'bad',reply_to:parent.id,parent_sender:'agent:a'})).status,403);
});
test('global authority rejects obsolete envelope injection and old native delivery after fenced reroute',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'global',key:'fence'}))).message;
 await m.fetch('agent:a','/api/messages/'+sent.id+'/readdress','POST',{recipient:'agent:c'},admin);
 assert.equal((await m.get('global').fetch(request('/_receive','POST',{mail:{id:sent.id,epoch:1,recipient:'agent:b'}}))).status,404);
 const old={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']};
 assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/delivered','POST',{phase:'claim',epoch:1,operation_id:'native:'+sent.id+':1'},old)).status,404);
 assert(m.nativeCalls.some(c=>c.path.endsWith('/mail-cancel')&&c.body.message_id===sent.id&&c.body.epoch===1));
});

test('central credential generations are encrypted, CAS fenced and provisioned only to approved hosts',async()=>{
 const s=state();let refreshes=0;
 const provider=async(url:string,init:any)=>{
  if(url==='https://auth.openai.com/oauth/token'){refreshes++;return Response.json({access_token:'synthetic-rotated-access',refresh_token:'synthetic-rotated-refresh',expires_in:3600});}
  throw new Error('unexpected test provider URL');
 };
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'11'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 const files={'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-access',refresh_token:'synthetic-refresh'},last_refresh:'2000-01-01T00:00:00Z'})};
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}))).status,200);
 const stored=(s.database.prepare('SELECT sealed FROM credentials WHERE id=1').get() as any).sealed;assert.equal(stored.includes('synthetic-access'),false);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}))).status,409);
 const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['machine:offer']};
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,403);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const provision=await data(await account.fetch(request('/api/account/credentials','GET',undefined,host)));assert.equal(provision.generation,2);assert.equal(refreshes,1);assert.match(provision.files['.codex/auth.json'],/synthetic-rotated-access/);
 assert.equal((await account.fetch(request('/api/account/credentials','POST',{generation:1},host))).status,409);
 assert.equal((await account.fetch(request('/api/account/credentials','POST',{generation:2},host))).status,200);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:[]}));assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,403);
 assert.equal((await account.fetch(request('/api/account','PATCH',{provider:'claude',enabled:true}))).status,409);
});
test('scheduled provider discovery records real quota, reset expiry alerts, and deduplicates alert stages',async()=>{
 const s=state();const called:string[]=[];const expiry=Date.now()+40*3600000;
 const provider=async(url:string)=>{called.push(url);
  if(url==='https://chatgpt.com/backend-api/wham/usage')return Response.json({rate_limit:{primary_window:{used_percent:12},secondary_window:{used_percent:60}}});
  if(url==='https://chatgpt.com/backend-api/wham/rate-limit-reset-credits')return Response.json({credits:[{id:'grant1',expires_at:expiry,status:'available',title:'Full reset'}]});
  throw new Error('unexpected URL');
 };
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'22'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-access',refresh_token:'synthetic-refresh'}})},expected_generation:0}));
 await account.fetch(request('/api/account/discovery','PUT',{enabled:true,interval_ms:21600000}));
 s.database.prepare('UPDATE discovery SET next_at=? WHERE id=1').run(Date.now()-1);clearFixtureCache(account);await account.alarm();assert.equal(called.length,2);
 const observed=await data(await account.fetch(request('/api/account/quota')));assert.equal(observed.quota.remaining,40);assert.equal(observed.fresh,true);
 let alerts=await data(await account.fetch(request('/api/account/alerts')));assert.equal(alerts.items.length,1);assert.equal(alerts.items[0].kind,'reset_expiry_36h');assert(alerts.items[0].remaining_ms>36*3600000);
 // Keep the same grant expiry identity while advancing the test clock near expiry.
 const realNow=Date.now;Date.now=()=>expiry-23*3600000;
 try{await account.alarm();await account.alarm();}finally{Date.now=realNow;}
 alerts=await data(await account.fetch(request('/api/account/alerts')));assert.equal(alerts.items.filter((a:any)=>a.kind==='reset_expiry_24h').length,1);
});
test('unknown provider collector fails closed with an explicit discovery alert, never a fabricated quota',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'33'.repeat(32)});
 await account.fetch(request('/api/account','PATCH',{provider:'gemini',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.gemini/oauth_creds.json':'{"access_token":"synthetic"}'},expected_generation:0}));
 const result=await account.fetch(request('/api/account/discovery','POST',{}));assert.equal(result.status,503);
 const observed=await data(await account.fetch(request('/api/account/quota')));assert.equal(observed.quota,null);assert.equal(observed.fresh,false);
 assert.equal((await data(await account.fetch(request('/api/account/alerts')))).items[0].kind,'provider_collector_unavailable');
});
test('message completion and acceptance retain distinct idempotent receipt stages',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'work',key:'stages'}))).message;
 for(const stage of ['accept','complete','complete'])assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/${stage}`,'POST',{})).status,200);
 const status=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/status`));
 assert.equal(status.events.filter((e:any)=>e.stage==='complete').length,1);assert.equal(status.events.filter((e:any)=>e.stage==='accept').length,1);assert(status.message.completed_at);assert(status.message.accepted_at);
});
test('one durable message stage is immediately shared by both views without a receipt-forwarding transport',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'work',key:'atomic-stage'}))).message;
 m.flags.blockReceipts=true;assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/complete','POST',{})).status,200);
 const sender=await data(await m.fetch('agent:a','/api/messages/'+sent.id+'/status')),recipient=await data(await m.fetch('agent:b','/api/messages/'+sent.id+'/status'));assert(sender.message.completed_at);assert.equal(sender.message.completed_at,recipient.message.completed_at);
 m.restart('global');assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/complete','POST',{})).status,200);
 const replay=await data(await m.fetch('agent:a','/api/messages/'+sent.id+'/status'));assert.equal(replay.events.filter((e:any)=>e.stage==='complete').length,1);assert.equal(m.stores.get('global')!.ctx.alarm,null);
});

test('refresh has one owner and a host revoked during refresh receives no credential bundle',async()=>{
 const s=state();let refreshes=0;let release!:()=>void;let started!:()=>void;
 const gate=new Promise<void>(resolve=>{release=resolve;}),seen=new Promise<void>(resolve=>{started=resolve;});
 const provider=async(url:string)=>{assert.equal(url,'https://auth.openai.com/oauth/token');refreshes++;started();await gate;return Response.json({access_token:'rotated-synthetic',refresh_token:'rotated-refresh'});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'44'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-old',refresh_token:'synthetic-refresh'}})},expected_generation:0}));
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 const first=account.fetch(request('/api/account/credentials','GET',undefined,host));await seen;
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,409);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'other',refresh_token:'other'}})},expected_generation:1}))).status,409);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:[]}));release();const response=await first;assert.equal(response.status,403);assert.equal(refreshes,1);assert.equal((await response.text()).includes('rotated-synthetic'),false);
});
test('failed quota collection invalidates the weight observation but does not block credential delivery',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'55'.repeat(32),HUB2_PROVIDER_FETCH:(async()=>new Response('{}',{status:503})) as any});
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:true,value:{access:'synthetic'}}])},expected_generation:0}));await quota(account);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,503);
 assert.equal((await data(await account.fetch(request('/api/account/quota')))).fresh,false);
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,{id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]}))).status,200);
});
test('an older failed probe cannot invalidate a newer successful observation',async()=>{
 const s=state();let release!:()=>void,started!:()=>void;const gate=new Promise<void>(r=>{release=r;}),seen=new Promise<void>(r=>{started=r;});let calls=0;
 const provider=async(url:string)=>{if(url.endsWith('/usage')){calls++;if(calls===1){started();await gate;return new Response('{}',{status:503});}return Response.json({rate_limit:{primary_window:{used_percent:10}}});}return Response.json({credits:[]});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'66'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic',refresh_token:'synthetic'}})},expected_generation:0}));
 const older=account.fetch(request('/api/account/discovery','POST',{}));await seen;
 assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,200);release();assert.equal((await older).status,409);
 const current=await data(await account.fetch(request('/api/account/quota')));assert.equal(current.fresh,true);assert.equal(current.quota.remaining,90);
});
test('mailbox conjunctively applies both filters with bounded continuation instead of dropping state',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'work',key:'filter'}))).message;
 const empty=await data(await m.fetch('agent:b',`/api/messages?thread=${sent.thread_id}&state=completed`));assert.equal(empty.items.length,0);assert.equal(empty.next,null);
 await m.fetch('agent:b',`/api/messages/${sent.id}/complete`,'POST',{epoch:1});const found=await data(await m.fetch('agent:b',`/api/messages?thread=${sent.thread_id}&state=completed`));assert.equal(found.items[0].id,sent.id);
 assert.equal((await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',{recipient:'agent:c'},admin)).status,409);
});
test('reset-only transport and parsing failures preserve separately proved provider quota',async()=>{
 for(const failure of ['transport','json','oversize']){
  const s=state(),provider=async(url:string)=>{if(url.endsWith('/usage'))return Response.json({rate_limit:{primary_window:{used_percent:5}}});if(failure==='transport')throw new Error('synthetic transport failure');return failure==='json'?new Response('invalid json'):new Response('x'.repeat(131073));};
  const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'77'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
  await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
  await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic',refresh_token:'synthetic'}})},expected_generation:0}));
  assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,503);
  const current=await data(await account.fetch(request('/api/account/quota')));assert.equal(current.fresh,true,failure);assert.equal(current.quota.remaining,95);
 }
});
test('approved host refresh lease supports blocked-egress repair, CAS writeback, rejection, and candidate reconciliation',async()=>{
 const s=state();let providerCalls=0;const provider=async(url:string)=>{providerCalls++;assert.equal(url,'https://chatgpt.com/backend-api/wham/usage');return Response.json({rate_limit:{primary_window:{used_percent:10}}});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'88'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 const auth=(stamp:string,token:string)=>({'.codex/auth.json':JSON.stringify({tokens:{access_token:token,refresh_token:'synthetic-refresh'},last_refresh:stamp})});
 await account.fetch(request('/api/account/credentials','PUT',{files:auth('2000-01-01T00:00:00Z','synthetic-old'),expected_generation:0}));await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1','h2']}));
 const h1={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]},h2={id:'machine:h2',kind:'machine',resource_id:'h2',scopes:[]};
 const lease=await data(await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h1)));assert(lease.lease);
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h2))).status,409);
 const repair=await data(await account.fetch(request('/api/account/credentials?refresh_lease='+encodeURIComponent(lease.lease),'GET',undefined,h1)));assert.equal(repair.generation,1);assert.equal(providerCalls,0,'leased host reads repair bundle without blocked central refresh');
 const rotated=auth('2026-11-04T12:00:00Z','synthetic-host-rotated');
 const written=await data(await account.fetch(request('/api/account/rotation','POST',{expected_generation:1,lease:lease.lease,files:rotated},h1)));assert.equal(written.generation,2);
 const current=await data(await account.fetch(request('/api/account/rotation','POST',{expected_generation:2,files:rotated},h1)));assert.equal(current.unchanged,true);assert.equal(current.generation,2);
 assert.equal((await account.fetch(request('/api/account/credential-rejection','POST',{generation:2,reason:'provider_unauthorized'},h2))).status,200);
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,h2))).status,409);
 const newer=auth('2026-11-04T13:00:00Z','synthetic-newer-host');
 const conflict=await account.fetch(request('/api/account/rotation','POST',{expected_generation:1,files:newer},h1));assert.equal(conflict.status,409);const candidate=await data(conflict);assert(candidate.candidate_id);
 const reconciled=await data(await account.fetch(request('/api/account/reconcile','POST',{candidate_id:candidate.candidate_id,expected_generation:2})));assert.equal(reconciled.generation,3);assert.equal(providerCalls,1);
 assert.equal((s.database.prepare('SELECT state FROM credential_candidates WHERE id=?').get(candidate.candidate_id) as any).state,'published');
});
test('credential ciphertext authenticates provider and generation as well as object identity',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'99'.repeat(32)});
 await account.fetch(request('/api/account','PATCH',{provider:'gemini',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.gemini/oauth_creds.json':'{"access_token":"synthetic"}'},expected_generation:0}));await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 s.database.prepare('UPDATE credentials SET generation=2 WHERE id=1').run();clearFixtureCache(account);assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,503);
 s.database.prepare('UPDATE credentials SET generation=1 WHERE id=1').run();clearFixtureCache(account);s.database.prepare('UPDATE account SET provider=? WHERE id=1').run('zai');clearFixtureCache(account);assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,503);
});
test('provider limit_reached updates quota for picker weighting without a reservation gate',async()=>{
 const s=state(),reset=Math.floor(Date.now()/1000)+3600;
 const provider=async(url:string)=>url.endsWith('/usage')?Response.json({rate_limit:{limit_reached:true,primary_window:{used_percent:5,reset_at:reset}}}):Response.json({credits:[]});
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'aa'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic',refresh_token:'synthetic'}})},expected_generation:0}));
 assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,200);const observed=await data(await account.fetch(request('/api/account/quota')));assert.equal(observed.quota.remaining,0);assert.equal(observed.quota.reset_at,reset*1000);
 assert.equal((await account.fetch(request('/api/account/reserve','POST',{}))).status,404);
});
test('OpenCode Go central collector accepts maintained active-device array and real usage shape',async()=>{
 const s=state();let calls=0;const provider=async(url:string,init:any)=>{calls++;assert.equal(url,'https://opencode.ai/zen/go/v1/usage');assert.equal(init.headers['User-Agent'],'opencode/1.19');return Response.json({usage:{rolling:{percent:10,resetsAt:'2026-11-05T00:00:00Z'},weekly:{usagePercent:30},monthly:{percent:60}}});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'bb'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 const files={'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:false,value:{access:'unused'}},{active:true,value:{access:'synthetic-active'}}])};
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}))).status,200);
 assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,200);
 const observed=await data(await account.fetch(request('/api/account/quota')));assert.equal(observed.quota.remaining,40);assert.equal(observed.fresh,true);assert.equal(calls,1);
});
test('caller epoch and readdress keys prevent stale receipts and delayed retries undoing a newer route',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'route',key:'route-fence'}))).message;
 const move={recipient:'agent:c',epoch:1,key:'move1'};
 const first=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',move,admin));assert.equal(first.message.epoch,2);
 assert.equal((await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',{...move,recipient:'agent:d'},admin)).status,409);
 const second=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',{recipient:'agent:b',epoch:2,key:'move2'},admin));assert.equal(second.message.epoch,3);
 const replay=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',move,admin));assert.equal(replay.message.epoch,2,'original operation returns its immutable result');
 const current=await data(await m.fetch('agent:a',`/api/messages/${sent.id}`));assert.equal(current.message.recipient,'agent:b');assert.equal(current.message.epoch,3);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/ack`,'POST',{epoch:1})).status,409);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/ack`,'POST',{epoch:3})).status,200);
});
test('native delivery claim is intent only, blocks readdress under uncertainty, and requires immutable owner receipt',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'native',key:'native-claim'}))).message;
 const h1={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']},h2={...h1,id:'machine:h2',resource_id:'h2'};
 const claimBody={phase:'claim',epoch:1,operation_id:'native:'+sent.id+':1'};
 const claim=await data(await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',claimBody,h1));assert.equal(claim.phase,'claimed');
 const status=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/status`));assert.equal(status.message.delivered_at,null);assert.equal(status.events.some((e:any)=>e.stage==='delivered'),false);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',claimBody,h2)).status,403);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',{...claimBody,operation_id:'changed'},h1)).status,409);
 assert.equal((await m.fetch('agent:a',`/api/messages/${sent.id}/readdress`,'POST',{recipient:'agent:c',epoch:1,key:'uncertain-move'},admin)).status,409);
 const body={phase:'receipt',epoch:1,operation_id:'native:'+sent.id+':1',claim_id:claim.claim_id,native_receipt:{provider:'aplexer',message_id:'native-physical-id',session_id:'session-test',recipient:'agent:b'}};
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',{...body,native_receipt:{...body.native_receipt,session_id:'wrong'}},h1)).status,400);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',body,h1)).status,200);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',body,h1)).status,200);
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',{...body,native_receipt:{...body.native_receipt,message_id:'changed-id'}},h1)).status,409);
 const final=await data(await m.fetch('agent:a',`/api/messages/${sent.id}/status`));assert(final.message.delivered_at);assert.equal(final.message.native_receipt.machine_id,'h1');assert.equal(final.events.filter((e:any)=>e.stage==='delivered').length,1);
});
test('refresh response not safely published stays reconciliable and is never blindly reissued',async()=>{
 const s=state();let refreshes=0;const env:any={HUB2_CREDENTIAL_KEY:'cc'.repeat(32)};
 env.HUB2_PROVIDER_FETCH=async(url:string)=>{assert.equal(url,'https://auth.openai.com/oauth/token');refreshes++;env.HUB2_CREDENTIAL_KEY='invalid-key';return Response.json({access_token:'synthetic-rotated',refresh_token:'synthetic-rotated-refresh'});};
 const account=new AccountDO(s.ctx,env);await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic',refresh_token:'synthetic'}})},expected_generation:0}));await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,503);assert.equal(refreshes,1);
 const attempt=s.database.prepare('SELECT state,sealed FROM credential_candidates WHERE base_generation=1').get() as any;assert.equal(attempt.state,'issued');assert.equal(attempt.sealed,'');
 env.HUB2_CREDENTIAL_KEY='cc'.repeat(32);assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,503);assert.equal(refreshes,1,'unknown external outcome does not replay refresh token');
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},host))).status,503,'unknown central effect cannot be replayed through a host lease');
 const attention=await data(await account.fetch(request('/api/account/alerts')));assert(attention.items.some((v:any)=>v.kind==='refresh_publication_reconciliation_required'));
});
test('expired host refresh permit remains uncertain until its exact owner proves no request occurred',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'dd'.repeat(32)});
 await account.fetch(request('/api/account','PATCH',{provider:'gemini',enabled:true}));await account.fetch(request('/api/account/credentials','PUT',{files:{'.gemini/oauth_creds.json':'{"access_token":"synthetic"}'},expected_generation:0}));await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1','h2']}));
 const h1={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]},h2={...h1,id:'machine:h2',resource_id:'h2'};
 const lease=await data(await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h1)));
 s.database.prepare('UPDATE credentials SET refresh_until=?').run(Date.now()-1);clearFixtureCache(account);
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h2))).status,503);
 const proof={generation:1,lease:lease.lease,outcome:'not-started'};
 assert.equal((await account.fetch(request('/api/account/refresh-outcome','POST',proof,h2))).status,409);
 assert.equal((await account.fetch(request('/api/account/refresh-outcome','POST',proof,h1))).status,200);
 assert.equal((await account.fetch(request('/api/account/refresh-outcome','POST',proof,h1))).status,200);
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h2))).status,200);
});
test('host rotation rejects primitive GO JSON instead of publishing a broken generation',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'ee'.repeat(32)});
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 const files={'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:true,value:{access:'synthetic'}}])};await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}));await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};assert.equal((await account.fetch(request('/api/account/rotation','POST',{files:{'.local/share/opencode-hub/device-auth.json':'1'},expected_generation:1},host))).status,400);
 assert.equal((s.database.prepare('SELECT generation FROM credentials').get() as any).generation,1);
});
test('native proof normalizes authenticated machine identity and both views survive missing alarm and restart',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'native',key:'proof-auth'}))).message;
 const h={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']},operation='native:'+sent.id+':1';
 const claim=await data(await m.fetch('agent:b','/api/messages/'+sent.id+'/delivered','POST',{phase:'claim',epoch:1,operation_id:operation},h));
 const proof={phase:'receipt',epoch:1,operation_id:operation,claim_id:claim.claim_id,native_receipt:{provider:'aplexer',message_id:'physical-identity',session_id:'session-test',recipient:'agent:b',machine_id:'forged'}};
 assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/delivered','POST',proof,h)).status,200);
 m.stores.get('global')!.ctx.alarm=null;m.restart('global');
 assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/delivered','POST',proof,h)).status,200);
 const status=await data(await m.fetch('agent:a','/api/messages/'+sent.id+'/status'));assert.equal(status.message.native_receipt.machine_id,'h1');assert.equal(status.events.filter((e:any)=>e.stage==='delivered').length,1);
});

test('global authority resolves authorized IDs and prefixes directly without a central message ACL projection',async()=>{
 const m=mailboxes();m.flags.blockDirectory=true;
 const sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'direct owner authority',key:'owner'}))).message;
 assert.equal((await m.fetch('agent:a','/api/messages/'+sent.id.slice(0,8))).status,200);
 assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id.slice(0,8))).status,200);
 assert.equal((await m.fetch('agent:c','/api/messages/'+sent.id)).status,404);
 assert.equal((await m.fetch('agent:c','/api/messages/'+sent.id.slice(0,8))).status,404);
 assert.equal((m.controlState.database.prepare("SELECT COUNT(*) AS n FROM object_routes WHERE kind='message'").get() as any).n,0);
 m.restart('global');assert.equal((await data(await m.fetch('agent:b','/api/messages'))).items[0].id,sent.id);
});

test('combined thread/state filter continues across nonmatching indexed pages without false completion',async()=>{
 const m=mailboxes();for(let i=0;i<3;i++){const sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'thread '+i,key:'thread-'+i}))).message;await m.fetch('agent:b',`/api/messages/${sent.id}/complete`,'POST',{epoch:1});}
 const all=await data(await m.fetch('agent:b','/api/messages?state=completed')),target=all.items[all.items.length-1];let cursor=null,items:any[]=[];let pages=0;
 do{const result=await data(await m.fetch('agent:b','/api/messages?state=completed&thread='+target.thread_id+'&limit=1'+(cursor?'&cursor='+encodeURIComponent(cursor):'')));items.push(...result.items);cursor=result.next;pages++;}while(cursor&&pages<5);
 assert.equal(pages,3);assert.deepEqual(items.map(v=>v.id),[target.id]);
});

test('native producer survives failed queue and ack handoffs without claiming delivery early',async()=>{
 const m=mailboxes();m.flags.blockMachine=true;
 const sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'durable native',key:'producer-retry'}))).message;
 const store=m.stores.get('agent:b')!,h={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']};
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'pending-machine');
 assert.equal((await m.fetch('agent:b',`/api/messages/${sent.id}/delivered`,'POST',{epoch:1,phase:'claim',operation_id:'native:'+sent.id+':1'},h)).status,409);
 m.restart('agent:b');m.flags.blockMachine=false;store.database.prepare('UPDATE native_outbox SET next_attempt=?').run(Date.now()-1);clearFixtureCache(m.get('agent:b'));await m.get('agent:b').alarm();
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'queued');
 assert.equal((await data(await m.fetch('agent:a',`/api/messages/${sent.id}/status`))).message.delivered_at,null);
 m.flags.blockMachine=true;assert.equal((await nativeDelivered(m,'agent:b',sent.id)).status,200);
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'pending-ack');
 m.restart('agent:b');m.flags.blockMachine=false;store.database.prepare('UPDATE native_outbox SET next_attempt=?').run(Date.now()-1);clearFixtureCache(m.get('agent:b'));await m.get('agent:b').alarm();
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'acked');
 assert(m.nativeCalls.some(c=>c.path.endsWith('/mail-ack')&&c.body.native_receipt.message_id==='native:'+sent.id+':1'));
});
test('unrouted native producer is idle until explicit durable directory wake, then queues once',async()=>{
 const m=mailboxes();m.controlState.database.prepare("UPDATE named_agents SET forward_session=NULL WHERE id='agent:b'").run();clearFixtureCache(m.control);
 const sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'later forward',key:'unrouted'}))).message,store=m.stores.get('agent:b')!;
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'unrouted');assert.equal(store.ctx.alarm,null);
 m.controlState.database.prepare("UPDATE named_agents SET forward_session='session-test' WHERE id='agent:b'").run();clearFixtureCache(m.control);
 m.restart('agent:b');await m.get('agent:b').fetch(request('/_resume-native','POST',{owner:'agent:b'}));await m.get('agent:b').alarm();
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'queued');
 assert.equal(m.nativeCalls.filter(c=>c.path.endsWith('/mail')&&c.body.message_id===sent.id).length,1);
});
test('actual forward update atomically journals wake and effect-then503 survives Control restart',async()=>{
 const m=mailboxes();m.controlState.database.prepare("UPDATE named_agents SET forward_session=NULL WHERE id='agent:b'").run();clearFixtureCache(m.control);
 await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'wake via control',key:'actual-forward'});
 const store=m.stores.get('agent:b')!;assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'unrouted');
 assert.equal((await m.control.fetch(request('/api/named-agents','POST',{name:'b',display_name:'B',forward_session:'session-test'}))).status,200);
 assert.equal((m.controlState.database.prepare('SELECT COUNT(*) AS n FROM mailbox_wakes').get() as any).n,1);
 m.flags.failWakeAfterEffect=true;await m.control.alarm();
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'pending-target');
 assert.equal((m.controlState.database.prepare('SELECT COUNT(*) AS n FROM mailbox_wakes').get() as any).n,1);
 m.restartControl();m.controlState.database.prepare('UPDATE mailbox_wakes SET next_attempt=?').run(Date.now()-1);clearFixtureCache(m.control);await m.control.alarm();
 assert.equal((m.controlState.database.prepare('SELECT COUNT(*) AS n FROM mailbox_wakes').get() as any).n,0);assert.equal(m.controlState.ctx.alarm,null);
 await m.get('agent:b').alarm();assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'queued');
});
test('phone read and ack stages remain independent of subsequent queued native claim and proof',async()=>{
 for(const stage of ['read','ack','accept','complete']){
  const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'phone first',key:'phone-'+stage}))).message;
  await m.fetch('agent:b','/api/messages/'+sent.id+'/'+stage,'POST',{epoch:1});
  const before=(m.stores.get('agent:b')!.database.prepare('SELECT state FROM messages').get() as any).state;
  assert.equal((await nativeDelivered(m,'agent:b',sent.id)).status,200);
  assert.equal((m.stores.get('agent:b')!.database.prepare('SELECT state FROM messages').get() as any).state,before);
  const status=await data(await m.fetch('agent:a','/api/messages/'+sent.id+'/status'));assert(status.message.delivered_at);
 }
});
test('directory forward update and completed wake cannot race an older null target into permanent idle',async()=>{
 const m=mailboxes();m.controlState.database.prepare("UPDATE named_agents SET forward_session=NULL WHERE id='agent:b'").run();clearFixtureCache(m.control);
 // First recipient resolution belongs to sender validation, so arm the race only
 // after that validation has run and before the recipient producer resolves.
 let recipientReads=0;
 const original=m.control.fetch.bind(m.control);
 m.control.fetch=async(r:Request)=>{
  const response=await original(r);
  if(new URL(r.url).pathname==='/_recipient'&&++recipientReads===2)m.flags.afterRecipient=async()=>{
   await original(request('/api/named-agents','POST',{name:'b',display_name:'B',forward_session:'session-test'}));
   await m.control.alarm();
  };
  return response;
 };
 const sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'forward race',key:'forward-race'}))).message;
 const store=m.stores.get('agent:b')!;
 assert.equal((m.controlState.database.prepare('SELECT COUNT(*) AS n FROM mailbox_wakes').get() as any).n,0);
 assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'pending-target');
 await m.get('agent:b').alarm();assert.equal((store.database.prepare('SELECT state FROM native_outbox').get() as any).state,'queued');
 assert(m.nativeCalls.some(c=>c.body.message_id===sent.id));
});
test('queued immutable target rotation raises durable sender/recipient attention and supports authorized epoch repair',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'rotating target',key:'rotation'}))).message;
 await m.control.fetch(request('/_routes/register','POST',{kind:'session',id:'session-new',owner:'h2',resource_id:'task2',participants:[]}));
 await m.control.fetch(request('/api/named-agents','POST',{name:'b',display_name:'B',forward_session:'session-new'}));
 m.flags.failWakeAfterEffect=true;await m.control.alarm();m.restartControl();m.controlState.database.prepare('UPDATE mailbox_wakes SET next_attempt=?').run(Date.now()-1);clearFixtureCache(m.control);await m.control.alarm();
 m.flags.blockMachine=true;await m.get('agent:b').alarm();
 assert.equal((m.stores.get('agent:b')!.database.prepare('SELECT state FROM native_outbox').get() as any).state,'attention-pending');
 m.restart('agent:b');m.flags.blockMachine=false;m.stores.get('agent:b')!.database.prepare('UPDATE native_outbox SET next_attempt=?').run(Date.now()-1);clearFixtureCache(m.get('agent:b'));await m.get('agent:b').alarm();
 assert.equal((m.stores.get('agent:b')!.database.prepare('SELECT state FROM native_outbox').get() as any).state,'attention');
 for(const owner of ['agent:a','agent:b']){const status=await data(await m.fetch(owner,'/api/messages/'+sent.id+'/status'));assert.equal(status.message.native_attention.reason,'forward_target_changed');assert.equal(status.message.native_attention.previous_session,'session-test');assert.equal(status.message.native_attention.current_session,'session-new');assert.equal(status.message.delivered_at,null);}
 const repaired=await data(await m.fetch('agent:a','/api/messages/'+sent.id+'/readdress','POST',{recipient:'agent:b',epoch:1,key:'repair-rotation'},admin));assert.equal(repaired.message.epoch,2);assert.equal(repaired.message.native_attention,null);assert.equal((await data(await m.fetch('agent:b','/api/messages/'+sent.id+'/status'))).message.native_attention,null);
 assert(m.nativeCalls.some(c=>c.path.endsWith('/mail-cancel')&&c.body.epoch===1));
 assert(m.nativeCalls.some(c=>c.path.endsWith('/mail')&&c.body.epoch===2&&c.body.session_id==='session-new'));
});
test('claimed native effect stays pinned on forward rotation and is never duplicated to a new target',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'pinned',key:'claimed-rotation'}))).message;
 const h={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']},claim={phase:'claim',epoch:1,operation_id:'native:'+sent.id+':1'};
 assert.equal((await m.fetch('agent:b','/api/messages/'+sent.id+'/delivered','POST',claim,h)).status,201);
 await m.control.fetch(request('/_routes/register','POST',{kind:'session',id:'session-new',owner:'h2',resource_id:'task2',participants:[]}));
 await m.control.fetch(request('/api/named-agents','POST',{name:'b',display_name:'B',forward_session:'session-new'}));await m.control.alarm();
 assert.equal((await data(await m.fetch('agent:b','/api/messages/'+sent.id+'/status'))).message.native_attention,null);
 assert.equal((await nativeDelivered(m,'agent:b',sent.id)).status,200);
 assert.equal(m.nativeCalls.filter(c=>c.path.endsWith('/mail')&&c.body.session_id==='session-new').length,0);
});

test('zai-central imports plaintext coding-plan key, collects maintained token windows, syncs hosts and never OAuth-refreshes static keys',async()=>{
 const s=state();s.ctx.id={name:'zai-central',toString:()=> 'synthetic-zai-central'};const calls:string[]=[];let unauthorized=false,invalid=false;
 const provider=async(url:string,init:any)=>{calls.push(url);assert.equal(url,'https://api.z.ai/api/monitor/usage/quota/limit');assert.equal(init.headers.Authorization,'Bearer synthetic-zai-coding-key');return unauthorized?new Response('{}',{status:401}):Response.json(invalid?{data:{limits:[{type:'TOKENS_LIMIT',unit:3}]}}:{data:{limits:[{type:'TOKENS_LIMIT',unit:3,percentage:12,nextResetTime:Date.now()+18000000},{type:'TOKENS_LIMIT',unit:6,percentage:41,nextResetTime:Date.now()+604800000},{type:'TIME_LIMIT',unit:5,percentage:0}]}});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'44'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 assert.equal((await account.fetch(request('/api/account','PATCH',{provider:'zai',enabled:true}))).status,200);
 const files={'.config/goz/config.json':JSON.stringify({zai_token:'synthetic-zai-coding-key'})};
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0,account_id:'shared-zai',provider:'zai'}))).status,400);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files:{'.config/goz/config.json':'{"zai_token":"enc:v1:encrypted"}'},expected_generation:0}))).status,400);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files:{'.zcode/v2/credentials.json':'{"token":"encrypted-app-store"}'},expected_generation:0}))).status,400);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0,account_id:'zai-central',provider:'zai'}))).status,200);
 const observed=await data(await account.fetch(request('/api/account/discovery','POST',{})));assert.equal(observed.remaining,59);
 const snapshot=await data(await account.fetch(request('/api/account/quota')));assert.equal(snapshot.fresh,true);assert.equal(snapshot.quota.source,'provider:zai:generation:1');
 const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['machine:offer']};await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const sync=await data(await account.fetch(request('/api/account/credentials','GET',undefined,host)));assert.deepEqual(sync.files,files);assert.equal(sync.generation,1);
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},host))).status,409);
 invalid=true;assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,503);assert.equal((await data(await account.fetch(request('/api/account/quota')))).fresh,false);
 invalid=false;unauthorized=true;assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,503);
 assert.equal(calls.every(url=>url==='https://api.z.ai/api/monitor/usage/quota/limit'),true);assert.equal((s.database.prepare('SELECT COUNT(*) AS n FROM credential_candidates').get() as any).n,0);
});
test('zai configuration and policy refuse retired account aliases without banning the maintained engine name',async()=>{
 const s=state();s.ctx.id={name:'shared-zai',toString:()=> 'synthetic-retired'};const account=new AccountDO(s.ctx);
 assert.equal((await account.fetch(request('/api/account','PATCH',{provider:'zai',enabled:true}))).status,400);
 const control=new ControlDO(state().ctx,{} as any),candidate={id:'central',engine:'zcodex',model:'glm-5.3-flash',account_id:'zai-central',weight:1,capabilities:['interactive'],enabled:true};
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[{...candidate,account_id:'shared-zai'}]}))).status,400);
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[{...candidate,account_id:'zcodex'}]}))).status,400);
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[{...candidate,model:'glm-5.4'}]}))).status,400);
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[candidate]}))).status,200,'zcodex+zai-central is the maintained GLM write');
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[{...candidate,engine:'codex'}]}))).status,400,'zai-central never pairs with an unrelated engine');
 const claude={id:'claude-sonnet-medium',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:['interactive'],enabled:true};
 assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[claude]}))).status,200);
 for(const invalid of [
  {...claude,model:'opus',effort:'max'},
  {...claude,model:'haiku'},
  {...claude,effort:'low'},
  {...claude,engine:'codex',model:'gpt-6-luna',effort:'medium'},
  {...claude,engine:'codex',model:'gpt-6-astra',effort:'max'},
 ])assert.equal((await control.fetch(request('/api/model-policy','PUT',{candidates:[invalid]}))).status,400,JSON.stringify(invalid));
});

test('passive publication reads and a durable Claude 429 deadline prevent redundant OAuth probes',async()=>{
 for(const retry of ['3600','date',null]){
  const s=state();let calls=0,limited=true;
  const header=retry==='date'?new Date(Date.now()+45*60_000).toUTCString():retry;
  const provider=async()=>{
   calls++;
   return limited?new Response(null,{status:429,headers:header?{'Retry-After':header}:{}})
    :Response.json({seven_day:{utilization:12}});
  };
  const env={HUB2_CREDENTIAL_KEY:'cc'.repeat(32),HUB2_PROVIDER_FETCH:provider as any};
  let account=new AccountDO(s.ctx,env);
  await account.fetch(request('/api/account','PATCH',{provider:'claude',enabled:true}));
  const files={'.claude/.credentials.json':JSON.stringify({claudeAiOauth:{accessToken:'synthetic-access',expiresAt:Date.now()+3600_000}})};
  assert.equal((await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files}))).status,200);
  assert.equal((await data(await account.fetch(request('/api/account?passive=1')))).fresh,false);
  assert.equal(calls,0,'a publisher metadata lookup must never trigger the provider');
  assert.equal((await quota(account)).status,200);
  const throttled=await data(await account.fetch(request('/api/account/discovery','POST',{})));
  assert.equal(throttled.error,'quota_http_refused');
  assert.equal((await data(await account.fetch(request('/api/account?passive=1')))).fresh,true);
  const deadline=s.database.prepare('SELECT retry_at FROM claude_quota_cooldown WHERE id=1').get() as {retry_at:number};
  const expected=retry==='date'?Date.parse(header!):Date.now()+(retry==='3600'?3600:300)*1000;
  assert(Math.abs(deadline.retry_at-expected)<2000,'respect the provider deadline, even when it exceeds 30 minutes');
  s.database.exec('UPDATE quota SET valid_until=0');
  account=new AccountDO(s.ctx,env);
  assert.equal((await data(await account.fetch(request('/_internal/routing')))).fresh,false);
  assert.equal((await data(await account.fetch(request('/api/account/discovery','POST',{})))).error,'quota_probe_backoff');
  assert.equal(calls,1,'lazy and forced collection both honor the durable cooldown');
  s.database.exec('UPDATE claude_quota_cooldown SET retry_at=0; UPDATE probes SET retry_at=0');
  clearFixtureCache(account);
  limited=false;
  assert.equal((await data(await account.fetch(request('/api/account')))).fresh,true);
  assert.equal(calls,2);
 }
});

test('picker routing refreshes expiring Claude OAuth and alerts while excluding an expired credential',async()=>{
 const s=state();let refreshAccepted=false,refreshCalls=0,usageCalls=0;
 const provider=async(url:string)=>{
  if(url==='https://platform.claude.com/v1/oauth/token'){
   refreshCalls++;
   return refreshAccepted
    ?Response.json({access_token:'synthetic-rotated-access',refresh_token:'synthetic-rotated-refresh',expires_in:3600})
    :new Response(JSON.stringify({error:'invalid_grant'}),{status:400});
  }
  if(url==='https://api.anthropic.com/api/oauth/usage'){
   usageCalls++;
   return Response.json({five_hour:{utilization:10,resets_at:new Date(Date.now()+3600000).toISOString()},seven_day:{utilization:20,resets_at:new Date(Date.now()+86400000).toISOString()}});
  }
  throw Error('unexpected deterministic Claude provider URL');
 };
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'cc'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'claude',enabled:true,min_remaining:10}));
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:{'.claude/.credentials.json':JSON.stringify({claudeAiOauth:{accessToken:'synthetic-expired-access',refreshToken:'synthetic-rejected-refresh',expiresAt:Date.now()-1000}})}}));
 await account.fetch(request('/api/account/quota','PUT',{remaining:80,captured_at:Date.now(),valid_until:Date.now()+60000,source:'provider:claude:generation:1'}));
 const expired=await data(await account.fetch(request('/_internal/routing')));
 assert.equal(expired.credential_usable,false);assert.equal(expired.credential_status,'expired');assert.equal(refreshCalls,1);
 const alerts=await data(await account.fetch(request('/api/account/alerts')));
 assert(alerts.items.some((alert:any)=>alert.kind==='credential_expired'),'expired OAuth must create a durable operator alert');
 refreshAccepted=true;
 const refreshed=await data(await account.fetch(request('/_internal/routing')));
 assert.equal(refreshed.credential_usable,true);assert.equal(refreshed.credential_status,'ready');assert.equal(refreshed.credential_generation,2);
 assert.equal(refreshCalls,2);assert.equal(usageCalls,1,'a successful refresh re-collects quota under its new generation');
 assert.equal(refreshed.quota.source,'provider:claude:generation:2');
});

test('concurrent global reroute retries share one operation and a no-change key cannot later mutate another target',async()=>{
 const m=mailboxes(),sent=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'concurrent',key:'concurrent-move'}))).message,path='/api/messages/'+sent.id+'/readdress',move={recipient:'agent:c',key:'move-once',epoch:1};
 const results=await Promise.all([m.fetch('agent:a',path,'POST',move,admin),m.fetch('agent:a',path,'POST',move,admin)]);
 assert.equal(results.every(r=>r.status===200||r.status===202),true);
 const current=(await data(await m.fetch('agent:a','/api/messages/'+sent.id))).message;assert.equal(current.epoch,2);assert.equal(current.recipient,'agent:c');
 assert.equal((await m.fetch('agent:a',path,'POST',{recipient:'agent:c',key:'no-change',epoch:2},admin)).status,200);
 assert.equal((await m.fetch('agent:a',path,'POST',{recipient:'agent:d',key:'no-change',epoch:2},admin)).status,409);
});
test('global physical native receipt cannot be reused for another sender or recipient message',async()=>{
 const m=mailboxes(),h={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:['message:delivery','mailbox:agent:b']};
 const first=(await data(await m.fetch('agent:a','/api/messages','POST',{recipient:'agent:b',body:'one',key:'physical-one'}))).message;
 assert.equal((await nativeDelivered(m,'agent:b',first.id)).status,200);
 const second=(await data(await m.fetch('agent:c','/api/messages','POST',{recipient:'agent:b',body:'two',key:'physical-two'}))).message,op='native:'+second.id+':1';
 const claim=await data(await m.fetch('agent:b','/api/messages/'+second.id+'/delivered','POST',{phase:'claim',epoch:1,operation_id:op},h));
 const replay={phase:'receipt',epoch:1,operation_id:op,claim_id:claim.claim_id,native_receipt:{provider:'aplexer',message_id:'native:'+first.id+':1',session_id:'session-test',recipient:'agent:b'}};
 assert.equal((await m.fetch('agent:b','/api/messages/'+second.id+'/delivered','POST',replay,h)).status,409);
 assert.equal((await data(await m.fetch('agent:c','/api/messages/'+second.id+'/status'))).message.delivered_at,null);
});

test('stale authorized views and placement coalesce with actual scheduled collector work, without quota PUT',async()=>{
 const s=state();let calls=0,release!:()=>void,entered!:()=>void;const waiting=new Promise<void>(r=>entered=r),gate=new Promise<void>(r=>release=r);
 const provider=async()=>{calls++;entered();await gate;return Response.json({usage:{rolling:{percent:20},weekly:{usagePercent:30}}});};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'55'.repeat(32),HUB2_PROVIDER_FETCH:provider as any});
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:{'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:true,value:{access:'synthetic-go-token'}}])}}));
 await account.fetch(request('/api/account/discovery','PUT',{enabled:true,interval_ms:21600000}));
 (account as any).db.run('UPDATE discovery SET next_at=?',Date.now()-1);
 assert.equal((await account.fetch(request('/api/account/quota','GET',undefined,{id:'agent:denied',kind:'agent',scopes:[]}))).status,403);assert.equal(calls,0);
 const views=Array.from({length:8},()=>account.fetch(request('/api/account/quota'))),placement=account.fetch(request('/_internal/routing'));
 await waiting;const scheduled=account.alarm();await Promise.resolve();assert.equal(calls,1);release();
 const results=await Promise.all(views);await placement;await scheduled;
 for(const result of results){const snapshot=await data(result);assert.equal(snapshot.fresh,true);assert.equal(snapshot.quota.remaining,70);assert.equal(snapshot.quota.source,'provider:go:generation:1');}
 assert.equal(calls,1);
});
test('failed lazy probe has durable backoff while explicit operator probe can repair immediately',async()=>{
 const s=state();let calls=0,fail=true;const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'66'.repeat(32),HUB2_PROVIDER_FETCH:(async()=>{calls++;return fail?new Response('{}',{status:503}):Response.json({usage:{rolling:{percent:10}}});}) as any});
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:{'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:true,value:{access:'synthetic-go-token'}}])}}));
 assert.equal((await data(await account.fetch(request('/api/account/quota')))).fresh,false);
 assert.equal((await data(await account.fetch(request('/_internal/routing')))).fresh,false);assert.equal(calls,1);
 const restarted=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'66'.repeat(32),HUB2_PROVIDER_FETCH:(async()=>{calls++;return Response.json({usage:{rolling:{percent:10}}});}) as any});
 assert.equal((await data(await restarted.fetch(request('/api/account/quota')))).fresh,false);assert.equal(calls,1);
 fail=false;assert.equal((await restarted.fetch(request('/api/account/discovery','POST',{}))).status,200);
 assert.equal((await data(await restarted.fetch(request('/api/account/quota')))).fresh,true);assert.equal(calls,2);
});

test('default native homes receive access-only material and approved host metadata is account scoped',async()=>{
 const s=state(),expiry=Math.floor(Date.now()/1000)+864000,token='e30.'+btoa(JSON.stringify({exp:expiry})).replaceAll('=','')+'.synthetic',account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'77'.repeat(32),HUB2_PROVIDER_FETCH:(async(url:any)=>Response.json(String(url).includes('resetcredits')?{credits:[]}:{rate_limit:{primary_window:{used_percent:20,reset_at:expiry},secondary_window:{used_percent:30,reset_at:expiry}}})) as any});
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 const files={'.codex/auth.json':JSON.stringify({tokens:{access_token:token,refresh_token:'synthetic-controller-refresh'},last_refresh:new Date().toISOString()})};
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files}));
 const host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 assert.equal((await account.fetch(request('/api/account','GET',undefined,host))).status,403);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const metadata=await data(await account.fetch(request('/api/account/credentials?metadata=1','GET',undefined,host)));assert.equal(metadata.generation,1);assert.equal(metadata.files,undefined);
 const access=await data(await account.fetch(request('/api/account/credentials?min_validity_ms=7560000','GET',undefined,host)));
 assert.equal(access.generation,1);assert.equal(access.refresh_material,false);assert.equal(access.access_expires_at,expiry*1000);assert.equal(JSON.parse(access.files['.codex/auth.json']).tokens.refresh_token,'');assert.equal(JSON.parse(access.files['.codex/auth.json']).tokens.access_token,token);assert.equal(JSON.parse(access.files['.codex/auth.json']).last_refresh,JSON.parse(files['.codex/auth.json']).last_refresh);
 const lease=await data(await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},host)));
 const controller=await data(await account.fetch(request('/api/account/credentials?refresh_lease='+lease.lease,'GET',undefined,host)));assert.equal(JSON.parse(controller.files['.codex/auth.json']).tokens.refresh_token,'synthetic-controller-refresh');assert.equal(controller.refresh_material,true);
 const view=await data(await account.fetch(request('/api/account','GET',undefined,host)));assert.equal(view.account.provider,'codex');
 await account.fetch(request('/api/account/hosts','PUT',{hosts:[]}));assert.equal((await account.fetch(request('/api/account','GET',undefined,host))).status,403);
});
test('expired issued refresh permit still fences a different host rotation and wrong material retrieval',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'88'.repeat(32)}),h1={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]},h2={...h1,id:'machine:h2',resource_id:'h2'};
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 const auth=(stamp:string)=>({'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-access',refresh_token:'synthetic-refresh'},last_refresh:stamp})});
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:auth('2026-11-01T00:00:00Z')}));
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1','h2']}));
 const lease=await data(await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h1)));
 (account as any).db.run('UPDATE credentials SET refresh_until=?',Date.now()-1);
 assert.equal((await account.fetch(request('/api/account/credentials?refresh_lease='+lease.lease,'GET',undefined,h2))).status,409);
 const denied=await account.fetch(request('/api/account/rotation','POST',{expected_generation:1,files:auth('2026-11-04T00:00:00Z')},h2));assert.equal(denied.status,409);
 assert.equal((s.database.prepare('SELECT generation FROM credentials').get() as any).generation,1);
 const owned=await account.fetch(request('/api/account/rotation','POST',{expected_generation:1,lease:lease.lease,files:auth('2026-11-04T00:00:00Z')},h1));assert.equal(owned.status,200);
});
test('refresh material export rechecks the exact permit after real decrypt completes asynchronously',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'99'.repeat(32)}),h1={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]},h2={...h1,id:'machine:h2',resource_id:'h2'};
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:'synthetic-access',refresh_token:'synthetic-refresh'},last_refresh:new Date().toISOString()})}}));
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1','h2']}));
 const lease=await data(await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h1)));
 let entered!:()=>void,release!:()=>void;const started=new Promise<void>(r=>entered=r),gate=new Promise<void>(r=>release=r),real=(account as any).unseal.bind(account);
 (account as any).unseal=async(...args:any[])=>{const value=await real(...args);entered();await gate;return value;};
 const pending=account.fetch(request('/api/account/credentials?refresh_lease='+lease.lease,'GET',undefined,h1));await started;
 assert.equal((await account.fetch(request('/api/account/refresh-outcome','POST',{generation:1,lease:lease.lease,outcome:'not-started'},h1))).status,200);
 assert.equal((await account.fetch(request('/api/account/refresh-lease','POST',{generation:1},h2))).status,200);
 release();const refused=await pending;assert.equal(refused.status,409);assert.equal((await data(refused)).files,undefined);
});
test('credential provisioning remains independent of quota freshness',async()=>{
 const s=state(),exp=Math.floor(Date.now()/1000)+14400,jwt=(expiry:number)=>'e30.'+btoa(JSON.stringify({exp:expiry})).replaceAll('=','')+'.synthetic';let refreshes=0,usage=0,fail=true;
 const provider=async(url:string)=>{
  if(url==='https://auth.openai.com/oauth/token'){refreshes++;return Response.json({access_token:jwt(exp),refresh_token:'synthetic-new-controller'});}
  if(url.endsWith('/wham/usage')){usage++;return fail?new Response('{}',{status:503}):Response.json({rate_limit:{primary_window:{used_percent:20}}});}
  if(url.endsWith('/rate-limit-reset-credits'))return Response.json({credits:[]});
  throw Error('unexpected deterministic provider URL');
 };
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'aa'.repeat(32),HUB2_PROVIDER_FETCH:provider as any}),host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}));
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:{'.codex/auth.json':JSON.stringify({tokens:{access_token:jwt(1),refresh_token:'synthetic-old-controller'},last_refresh:'2000-01-01T00:00:00Z'})}}));
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const path='/api/account/credentials?min_validity_ms=7560000';
 assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,503);assert.equal(usage,1);
 const granted=await data(await account.fetch(request(path,'GET',undefined,host)));assert.equal(granted.generation,2);assert.equal(granted.refresh_material,false);assert.equal(refreshes,1);assert.equal(usage,1);
 fail=false;assert.equal((await account.fetch(request('/api/account/discovery','POST',{}))).status,200);assert.equal(usage,2);
 const quota=await data(await account.fetch(request('/api/account/quota')));assert.equal(quota.fresh,true);assert.equal(quota.quota.source,'provider:codex:generation:2');
});
test('credential delivery still requires an approved host and recovers after generation rotation',async()=>{
 const s=state(),account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'bb'.repeat(32)}),host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 await account.fetch(request('/api/account','PATCH',{provider:'go',enabled:true}));
 const files=(token:string)=>({'.local/share/opencode-hub/device-auth.json':JSON.stringify([{active:true,value:{access:token}}])});
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files:files('synthetic-one')}));
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,403);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,200);
 assert.equal((await account.fetch(request('/api/account/credential-rejection','POST',{generation:1,reason:'provider_unauthorized'},host))).status,200);
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,409);
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:1,files:files('synthetic-two')}));
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,200);
 await account.fetch(request('/api/account/hosts','PUT',{hosts:[]}));
 assert.equal((await account.fetch(request('/api/account/credentials','GET',undefined,host))).status,403);
});

test('failed central credential refresh maps to specific error rather than generic internal_error',async()=>{
 const s=state();
 const provider=async(url:string)=>{
  if(url==='https://platform.claude.com/v1/oauth/token'){
   return new Response(JSON.stringify({error:'invalid_grant'}),{status:400});
  }
  throw Error('unexpected test provider URL: '+url);
 };
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'dd'.repeat(32),HUB2_PROVIDER_FETCH:provider as any}),host={id:'machine:h1',kind:'machine',resource_id:'h1',scopes:[]};
 await account.fetch(request('/api/account','PATCH',{provider:'claude',enabled:true}));
 const files={'.claude/.credentials.json':JSON.stringify({claudeAiOauth:{accessToken:'synthetic-expired-access',refreshToken:'synthetic-rejected-refresh',expiresAt:Date.now()-1000}})};
 await account.fetch(request('/api/account/credentials','PUT',{expected_generation:0,files}));
 await account.fetch(request('/api/account/hosts','PUT',{hosts:['h1']}));
 const res=await account.fetch(request('/api/account/credentials?min_validity_ms=600000','GET',undefined,host));
 assert.equal(res.status,409);
 const body=await data(res);
 assert.equal(body.error,'provider_refresh_invalid_grant');
});


for(const provider of ['codex','claude'])for(const rotated of [false,true])test(`${provider} refresh ${rotated?'rotates supplied':'retains omitted'} refresh and ID tokens durably`,async()=>{
 const s=state(),path=provider==='codex'?'.codex/auth.json':'.claude/.credentials.json';
 const original=provider==='codex'?{tokens:{access_token:'synthetic-old-access',refresh_token:'synthetic-old-refresh',id_token:'synthetic-old-id'},last_refresh:'2000-01-01T00:00:00Z'}
  :{claudeAiOauth:{accessToken:'synthetic-old-access',refreshToken:'synthetic-old-refresh',expiresAt:1}};
 const files={[path]:JSON.stringify(original)},reply={access_token:'synthetic-new-access',expires_in:3600,...(rotated?{refresh_token:'synthetic-new-refresh',id_token:'synthetic-new-id'}:{})};
 const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'ee'.repeat(32),HUB2_PROVIDER_FETCH:async()=>Response.json(reply)});
 assert.equal((await account.fetch(request('/api/account','PATCH',{provider,enabled:true}))).status,200);
 assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}))).status,200);
 await (account as any).refreshProvider(provider,files,1);
 const stored=s.database.prepare('SELECT sealed,generation FROM credentials WHERE id=1').get() as any;
 assert.equal(stored.generation,2);
 const restored=await(account as any).unseal(stored.sealed,provider,stored.generation),auth=JSON.parse(restored[path]);
 const tokens=provider==='codex'?auth.tokens:auth.claudeAiOauth;
 assert.equal(tokens[provider==='codex'?'access_token':'accessToken'],'synthetic-new-access');
 assert.equal(tokens[provider==='codex'?'refresh_token':'refreshToken'],rotated?'synthetic-new-refresh':'synthetic-old-refresh');
 if(provider==='codex')assert.equal(tokens.id_token,rotated?'synthetic-new-id':'synthetic-old-id');
});


test('passive account routing observes credentials without refresh, quota probes or alert writes',async()=>{
 for(const variant of ['expired','near-expiry','gemini','zai-ready','zai-corrupt','missing']){
  const s=state();let providerCalls=0;
  if(variant.startsWith('zai-'))s.ctx.id={name:'zai-central',toString:()=> 'synthetic-zai-central'};
  const account=new AccountDO(s.ctx,{HUB2_CREDENTIAL_KEY:'ca'.repeat(32),HUB2_PROVIDER_FETCH:async()=>{providerCalls++;throw Error('passive provider access forbidden');}});
  try{
   const provider=variant==='gemini'?'gemini':variant.startsWith('zai-')?'zai':'claude';
   assert.equal((await account.fetch(request('/api/account','PATCH',{provider,enabled:true}))).status,200);
   if(variant!=='missing'){
    const files=provider==='gemini'?{'.gemini/oauth_creds.json':JSON.stringify({access_token:'synthetic-gemini'})}
     :provider==='zai'?{'.config/goz/config.json':JSON.stringify({zai_token:'synthetic-zai'})}
     :{'.claude/.credentials.json':JSON.stringify({claudeAiOauth:{accessToken:'synthetic-claude',refreshToken:'synthetic-refresh',expiresAt:Date.now()+(variant==='expired'?-10000:60000)}})};
    assert.equal((await account.fetch(request('/api/account/credentials','PUT',{files,expected_generation:0}))).status,200);
   }
   assert.equal((await account.fetch(request('/api/account/quota','PUT',{remaining:80,captured_at:Date.now(),valid_until:Date.now()+60000,source:'synthetic-passive'}))).status,200);
   s.database.exec('UPDATE quota SET captured_at=captured_at-120000,valid_until=valid_until-120000');clearFixtureCache(account);
   if(variant==='zai-corrupt'){s.database.exec("UPDATE credentials SET sealed='corrupt-ciphertext'");clearFixtureCache(account);}
   const before=(s.database.prepare('SELECT total_changes() AS n').get() as any).n;
   const schema=s.database.prepare('SELECT name,sql FROM sqlite_master ORDER BY name').all();
   const view=await data(await account.fetch(request('/_internal/routing-snapshot')));
   assert.equal((s.database.prepare('SELECT total_changes() AS n').get() as any).n,before,variant+' must not write');
   assert.deepEqual(s.database.prepare('SELECT name,sql FROM sqlite_master ORDER BY name').all(),schema);
   assert.equal(providerCalls,0,variant+' must not probe or refresh');
   assert.equal(view.fresh,false);assert.equal(view.quota.remaining,80);
   assert.equal(view.credential_usable,variant==='near-expiry'||variant==='zai-ready');
   assert.equal(view.credential_status,variant==='expired'?'expired':variant==='near-expiry'||variant==='zai-ready'?'ready':variant==='missing'?'missing':'unknown');
   assert.equal((s.database.prepare('SELECT COUNT(*) AS n FROM alerts').get() as any).n,0);
   assert.equal(view.credential_generation,variant==='missing'?null:1);
   assert.deepEqual(view.hosts,[]);
  }finally{s.database.close();}
 }
});
// Register the dedicated AccountDO credential-renewal regressions through this
// CI-invoked entrypoint (npm run test:accounts-mail) so they cannot go unrun.
await import('./account-credential-renewal.test.ts');
// Passive approved-host Claude credential retrieval (AccountDO + ControlDO route), same CI entrypoint.
await import('./account-passive-credential.test.ts');
test('human:me resolves to the caller\'s own human for humans, intake owners for sessions and delegated families, and refuses ambiguity (t3280u)',async()=>{
 const m=mailboxes(),db=m.controlState.database;
 db.prepare('INSERT INTO actor_directory(id,kind,enabled) VALUES(?,?,1)').run('human:alexey','human');
 db.prepare('INSERT INTO object_routes(kind,id,owner,resource_id,epoch,digest,participants_json) VALUES(?,?,?,?,?,?,?)').run('intake','intake-1','proj','proj',1,'synthetic-fixture',JSON.stringify(['human:alexey','operator']));
 db.prepare("INSERT INTO credentials(actor_id,kind,resource_id,generation,token_hash,scopes_json,family_id,created_at) VALUES('credential:1','operator','human:alexey','g','h','[]','fam-1',1)").run();
 clearFixtureCache(m.control);
 const send=async(owner:string,actor:any,key:string)=>m.get(owner).fetch(request('/api/messages','POST',{recipient:'human:me',body:'Research link https://example.test/moats',key},actor,owner));
 // A human credential posts into its own inbox, which the web Inbox lists.
 const own=await send('human:alexey',{id:'human:alexey',kind:'operator',scopes:['operator:admin']},'self');assert.equal(own.status,201);
 assert.equal((await data(own)).message.recipient,'human:alexey');
 // A Hub session worker reaches the human participant of its bound intake.
 const worker={id:'session:11111111-1111-4111-8111-111111111111',kind:'agent',resource_id:'intake-1',scopes:['message:send']};
 const fromSession=await data(await send(worker.id,worker,'session'));assert.equal(fromSession.message.recipient,'human:alexey');assert.equal(fromSession.message.sender,worker.id);
 // A delegated named agent resolves through the human owning its credential family.
 const delegated=await data(await send('agent:a',{id:'agent:a',kind:'agent',scopes:[],family_id:'fam-1'},'delegated'));assert.equal(delegated.message.recipient,'human:alexey');
 const inbox=await data(await m.fetch('human:alexey','/api/messages','GET',undefined,{id:'human:alexey',kind:'operator',scopes:['operator:admin']}));
 assert.deepEqual(inbox.items.map((v:any)=>v.sender).sort(),['agent:a','human:alexey',worker.id].sort());
 // With two humans and no binding, the alias never guesses.
 db.prepare('INSERT INTO actor_directory(id,kind,enabled) VALUES(?,?,1)').run('human:other','human');clearFixtureCache(m.control);
 const ambiguous=await send('agent:b',{id:'agent:b',kind:'agent',scopes:[]},'ambiguous');assert.equal(ambiguous.status,409);assert.equal((await data(ambiguous)).error,'ambiguous_recipient');
});
test('human:me for a session on a session-opened intake follows one hop and never falls back to another human (t3280u review)',async()=>{
 const m=mailboxes(),db=m.controlState.database,orchestrator='22222222-2222-4222-8222-222222222222';
 db.prepare('INSERT INTO actor_directory(id,kind,enabled) VALUES(?,?,1)').run('human:alexey','human');
 const route=db.prepare('INSERT INTO object_routes(kind,id,owner,resource_id,bound_intake_id,epoch,digest,participants_json) VALUES(?,?,?,?,?,?,?,?)');
 route.run('intake','intake-orch','proj','proj',null,1,'f',JSON.stringify(['human:bob']));
 route.run('session',orchestrator,'h1','proj','intake-orch',1,'f','[]');
 route.run('intake','intake-child','proj','proj',null,1,'f',JSON.stringify(['session:'+orchestrator]));
 route.run('intake','intake-orphan','proj','proj',null,1,'f',JSON.stringify(['operator']));
 route.run('intake','intake-corrupt','proj','proj',null,1,'f','{not json');
 clearFixtureCache(m.control);
 const worker=(intake:string)=>({id:'session:33333333-3333-4333-8333-333333333333',kind:'agent',resource_id:intake,scopes:['message:send']});
 const send=async(intake:string,key:string)=>{const a=worker(intake);return m.get(a.id).fetch(request('/api/messages','POST',{recipient:'human:me',body:'x',key},a,a.id));};
 // The orchestrator's human (bob), not the only browser-registered human (alexey).
 assert.equal((await data(await send('intake-child','hop'))).message.recipient,'human:bob');
 const orphan=await send('intake-orphan','orphan');assert.equal(orphan.status,404);assert.equal((await data(orphan)).error,'recipient_unknown');
 const corrupt=await send('intake-corrupt','corrupt');assert.equal(corrupt.status,503);assert.equal((await data(corrupt)).error,'route_acl_corrupt');
 // The replay digest covers the resolved human: same key + body replays, never re-targets.
 const again=await data(await send('intake-child','hop'));assert.equal(again.replayed,true);assert.equal(again.message.recipient,'human:bob');
});
test('human:me refuses a session worker whose intake route is missing and lists newest-first on order=desc (t3280u review)',async()=>{
 const m=mailboxes(),db=m.controlState.database;
 db.prepare('INSERT INTO actor_directory(id,kind,enabled) VALUES(?,?,1)').run('human:alexey','human');clearFixtureCache(m.control);
 const worker={id:'session:44444444-4444-4444-8444-444444444444',kind:'agent',resource_id:'intake-unregistered',scopes:['message:send']};
 const refused=await m.get(worker.id).fetch(request('/api/messages','POST',{recipient:'human:me',body:'x',key:'k'},worker,worker.id));
 assert.equal(refused.status,404);assert.equal((await data(refused)).error,'recipient_unknown');
 const human={id:'human:alexey',kind:'operator',scopes:['operator:admin']};
 for(const key of ['one','two','three'])assert.equal((await m.get(human.id).fetch(request('/api/messages','POST',{recipient:'human:me',body:key,key},human,human.id))).status,201);
 m.stores.get('global')!.database.exec("UPDATE messages SET created_at=CASE body WHEN 'one' THEN 1 WHEN 'two' THEN 2 ELSE 3 END");
 const first=await data(await m.fetch(human.id,'/api/messages?order=desc&limit=2','GET',undefined,human));
 assert.deepEqual(first.items.map((v:any)=>v.body),['three','two']);
 const rest=await data(await m.fetch(human.id,'/api/messages?order=desc&limit=2&cursor='+encodeURIComponent(first.next),'GET',undefined,human));
 assert.deepEqual(rest.items.map((v:any)=>v.body),['one']);assert.equal(rest.next,null);
 assert.equal((await m.fetch(human.id,'/api/messages?order=sideways','GET',undefined,human)).status,400);
});

// Legacy static caller cutover: reset observations are not redemption authority.
test('reset expiry observations require explicit approval and expose no redemption or execution transport',async()=>{
 const s=state();const calls:unknown[]=[];
 const account=new AccountDO(s.ctx,{HUB2_PROVIDER_FETCH:(async(...args:unknown[])=>{
  calls.push(args);throw new Error('synthetic provider must not execute');
 }) as any});
 try{
  assert.equal((await account.fetch(request('/api/account','PATCH',{provider:'codex',enabled:true}))).status,200);
  const grant={id:'synthetic-grant',expires_at:Date.now()+23*3600000,available:true,source:'synthetic-test'};
  const recorded=await data(await account.fetch(request('/api/account/resets','PUT',grant)));
  assert.deepEqual(recorded,{recorded:true,redemption:'explicit_approval_required'});
  const denied=await account.fetch(request('/api/account/resets','PUT',grant,{id:'agent:test',kind:'agent',scopes:[]}));
  assert.equal(denied.status,403);
  // Even an operator's explicit flag is not a provider-redemption API.
  for(const path of ['/api/account/resets','/api/account/resets/redeem','/api/account/resets/consume']){
   assert.equal((await account.fetch(request(path,'POST',{id:grant.id,approved:true}))).status,404);
  }
  await account.alarm();await account.alarm();
  const grants=await data(await account.fetch(request('/api/account/resets')));
  assert.equal(grants.items.length,1);assert.equal(grants.items[0].id,grant.id);
  assert.equal(grants.items[0].available,1);
  const alerts=await data(await account.fetch(request('/api/account/alerts')));
  assert.equal(alerts.items.filter((a:any)=>a.kind==='reset_expiry_24h'&&a.grant_id===grant.id).length,1);
  assert.deepEqual(calls,[],'observation/alerts/refused redemption never call the fake provider');
 }finally{s.database.close();}
});
test('maintained public host diagnostic projection is fixed, private and attempt-epoch fenced',()=>{
 // Invoke the actual projection on its real prototype; no constructor/alarm or HTTP fixture.
 const machine=Object.create(MachineDO.prototype);
 {
  const base={operation_id:'synthetic-operation',attempt:2,epoch:7,evidence_digest:null};
  const diagnostic={...base,reason:'workspace_unavailable',stage:'host_launch',
   detail:'token=synthetic-secret\u001b]0;private-path\u0007',gate_reason:'synthetic-secret',message:'synthetic-secret'};
  const row={...base,evidence_json:JSON.stringify({_hub_host_start_diagnostic:diagnostic})};
  const project=(value:any,reason='workspace_unavailable')=>(machine as any).hostStartDiagnostic(value,reason);
  assert.deepEqual(project(row),{stage:'host_launch',detail:'path does not exist; Hub will not create it'});
  assert.equal(JSON.stringify(project(row)).includes('synthetic-secret'),false);
  for(const field of ['operation_id','attempt','epoch']){
   const altered={...diagnostic,[field]:field==='operation_id'?'foreign':99};
   assert.equal(project({...row,evidence_json:JSON.stringify({_hub_host_start_diagnostic:altered})}),null);
  }
  assert.equal(project({...row,evidence_digest:'committed-proof'}),null);
  assert.equal(project({...row,evidence_json:'{}'}),null);
  assert.equal(project(row,'token=synthetic-secret'),null);
 }
});
