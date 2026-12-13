import {readFileSync} from 'node:fs';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { pickModelRoute, pickModelRouteDetailed, weightedChoice, buildRoutingPool } from '../src/model-picker.ts';
import type { RoutingSnapshot } from '../src/routing-pool.ts';
import {eligibleCandidates} from '../src/routing-pool.ts';
import {inheritedModelConstraints,normalizeModelConstraint,modelConstraintsAllow} from '../src/intake-model-constraints.ts';

test('semantic intake restrictions precede every advisory fallback and explicit hint',()=>{
 const sonnet={id:'renamed-sonnet-row',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true};
 const opus={...sonnet,id:'renamed-opus-row',model:'opus',weight:1e9};
 const rules=[{models_by_engine:{claude:['sonnet']},efforts:['medium','unspecified']}];
 assert.deepEqual(eligibleCandidates({version:22,candidates:[opus,sonnet]},
   {interactive:true,model_constraints:rules}).map(row=>row.id),[sonnet.id]);
 for(const input of [{model:'opus'},{tier:'deep'},{effort:'high'}]){
  const policy={version:22,candidates:[opus,{...opus,id:'opus-high',effort:'high'}]};
  assert.throws(()=>eligibleCandidates(policy,{interactive:true,model_constraints:rules,...input}),/model_policy_unavailable/);
 }
 assert.equal(modelConstraintsAllow({...sonnet,engine:'go',model:'muse',effort:undefined},rules),true);
 assert.equal(modelConstraintsAllow({...sonnet,engine:'go',model:'muse',effort:'high'},rules),false);
 assert.equal(eligibleCandidates({version:22,candidates:[opus,sonnet]},{interactive:true}).length,2,'global pool untouched');
});

test('intake constraint schema is closed, bounded and canonical; corrupt ancestry fails explicitly',()=>{
 assert.deepEqual(normalizeModelConstraint({models_by_engine:{CLAUDE:['sonnet','SONNET']},efforts:['medium','low']}),
   {models_by_engine:{claude:['sonnet']},efforts:['low','medium']});
 for(const invalid of [{},{models_by_engine:{}},{models_by_engine:{claude:[]}},{efforts:[]},
   {efforts:['turbo']},{efforts:['Medium']},{models_by_engine:{claude:['sonnet'],CLAUDE:['opus']}},{weight:0}])
  assert.throws(()=>normalizeModelConstraint(invalid),/invalid_model_constraints/);
 const root={id:'root',source_json:JSON.stringify({model_constraints:{models_by_engine:{claude:['sonnet']}}})};
 const child={id:'child',parent_intake_id:'root',source_json:JSON.stringify({model_constraints:{models_by_engine:{claude:['opus','sonnet']}}})};
 const rows=new Map([['root',root],['child',child]]);
 const inherited=inheritedModelConstraints('child',id=>rows.get(id));
 assert.equal(inherited.length,2);
 assert.equal(modelConstraintsAllow({engine:'claude',model:'opus'},inherited.map(row=>row.constraint)),false);
 assert.equal(modelConstraintsAllow({engine:'claude',model:'sonnet'},inherited.map(row=>row.constraint)),true);
 assert.throws(()=>inheritedModelConstraints('missing',()=>undefined),/ancestor_missing/);
 assert.throws(()=>inheritedModelConstraints('loop',()=>({id:'loop',parent_intake_id:'loop'})),/ancestry_invalid/);
 assert.throws(()=>inheritedModelConstraints('bad',()=>({id:'bad',source_json:'{"model_constraints":{"weight":0}}'})),/constraints_invalid/);
});

const candidates=[
 {id:'codex',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
 {id:'claude',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
 {id:'luna',engine:'codex',model:'gpt-6-luna',effort:'max',account_id:'codex',weight:1,capabilities:[],enabled:true},
 {id:'sol-high',engine:'codex',model:'gpt-6.1-sol',effort:'max',account_id:'codex',weight:100,capabilities:[],enabled:true},
 {id:'astra-high',engine:'codex',model:'gpt-6-astra',effort:'max',account_id:'codex',weight:100,capabilities:[],enabled:true},
 {id:'argon-high',engine:'gemini',model:'gemini-4-argon',effort:'max',account_id:'gemini',weight:100,capabilities:[],enabled:true},
 {id:'luna-medium',engine:'codex',model:'gpt-6-luna',effort:'medium',account_id:'codex',weight:100,capabilities:[],enabled:true},
 {id:'zai-central',engine:'zai',model:'glm-flash',account_id:'zai-central',weight:100,capabilities:[],enabled:true},
 {id:'haiku',engine:'claude',model:'haiku',effort:'medium',account_id:'claude',weight:100,capabilities:[],enabled:true},
 {id:'claude-sonnet-high',engine:'claude',model:'sonnet',effort:'max',account_id:'claude',weight:100,capabilities:[],enabled:true},
 {id:'claude-fable-5-2',engine:'claude',model:'fable',effort:'medium',account_id:'claude',weight:100,capabilities:[],enabled:true},
];

function envFor(quota:Record<string,number>,credentialUsable=false){
 const requests:string[]=[];
 const namespace=(kind:string)=>({idFromName:(id:string)=>id,get:(id:string)=>({fetch:async(url:string)=>{
  const parsed=new URL(url);requests.push(kind+':'+parsed.pathname+parsed.search);
  if(kind==='control'&&parsed.pathname==='/_routing-policy')return Response.json({version:1,candidates});
  if(kind==='control'&&parsed.pathname==='/api/directory')return Response.json({items:[{id:'h1'}],next:null});
  if(kind==='accounts'){
   return Response.json({account:{enabled:true},quota:id in quota?{remaining:quota[id],captured_at:Date.now(),valid_until:Date.now()+900000}:null,fresh:true,hosts:['h1'],credential_usable:credentialUsable});
  }
  if(kind==='machines')return Response.json({machine_id:'h1',connected:true,os:'linux',engines:['codex','claude','zcodex']});
  return Response.json({}, {status:404});
 }})});
 return {env:{CONTROL:namespace('control'),ACCOUNTS:namespace('accounts'),MACHINES:namespace('machines')} as any,requests};
}

test('weighted choice follows quota headroom and can select a non-default engine',async()=>{
 const {env,requests}=envFor({codex:10,claude:90},false);
 const route=await pickModelRoute(env,{interactive:true},()=>0.5);
 assert.equal(route.policy_id,'claude');
 assert.equal(route.engine,'claude');
 assert.equal(route.effort,'medium');
 assert.ok(requests.some(value=>value.includes('/_routing-policy')));
});

test('unhealthy credentials and missing quota do not become placement refusals for non-Codex engines',async()=>{
 const {env}=envFor({},false);
 const route=await pickModelRoute(env,{interactive:true,model:'sonnet',override_reason:'test explicit model'},()=>0);
 assert.equal(route.policy_id,'claude');
 assert.equal(route.quota_remaining,null);
});

test('Fable is excluded from automatic picks and available only when explicitly pinned',async()=>{
 const {env}=envFor({codex:10,claude:90},false);
 const automatic=await pickModelRoute(env,{interactive:true},()=>0.999999);
 assert.notEqual(automatic.policy_id,'claude-fable-5-2');
 const explicit=await pickModelRoute(env,{interactive:true,model:'claude-fable-5-2',override_reason:'Explicit request for Claude Fable 5.2'},()=>0);
 assert.equal(explicit.policy_id,'claude-fable-5-2');
 assert.equal(explicit.model,'fable');
 assert.equal(explicit.effort,'medium');
});

test('fallback can exclude failed candidates while enforcing model policy',async()=>{
 const {env}=envFor({codex:80,claude:90},false);
 const route=await pickModelRoute(env,{interactive:true,model:'gpt-6.1-sol',override_reason:'test explicit model',exclude_policy_ids:['claude']},()=>0);
 assert.equal(route.policy_id,'codex');
 assert.equal(route.model,'gpt-6.1-sol');
 assert.notEqual(route.policy_id,'zai-central');
 assert.notEqual(route.policy_id,'haiku');
 assert.notEqual(route.policy_id,'sol-high');
 assert.notEqual(route.policy_id,'astra-high');
 assert.notEqual(route.policy_id,'argon-high');
 assert.notEqual(route.policy_id,'luna-medium');
 assert.notEqual(route.policy_id,'claude-sonnet-high');
});

test('weightedChoice honors weights deterministically',()=>{
 assert.equal(weightedChoice([{value:'small',weight:1},{value:'large',weight:3}],()=>0.9),'large');
});

// Production-shaped pool (config/model-policy.json): per-account credential state and quota.
const pool=[
 {id:'codex-luna-max',engine:'codex',model:'gpt-6-luna',effort:'max',account_id:'codex',weight:1,capabilities:[],enabled:true},
 {id:'codex-sol-medium',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
 {id:'codex-astra-medium',engine:'codex',model:'gpt-6-astra',effort:'medium',account_id:'codex',weight:1,capabilities:['review-only'],enabled:true},
 {id:'claude-sonnet-medium',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
 {id:'claude-opus-medium',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
 {id:'go-muse',engine:'go',model:'opencode-go/muse-spark-1.3-contributor',account_id:'shared-go',weight:1,capabilities:[],enabled:true},
 {id:'zai-glm-flash',engine:'zai',model:'glm-5.3-flash',account_id:'zai-central',weight:1,capabilities:[],enabled:true},
 {id:'gemini-argon-medium',engine:'antigravity',model:'gemini-4-argon-medium',account_id:'gemini',weight:1,capabilities:[],enabled:true},
];
function poolEnv(usable:Record<string,boolean>,quota:Record<string,number>,engines=['claude','codex','go','zai'],policy=pool){
 const namespace=(kind:string)=>({idFromName:(id:string)=>id,get:(id:string)=>({fetch:async(url:string)=>{
  const parsed=new URL(url);
  if(kind==='control'&&parsed.pathname==='/_routing-policy')return Response.json({version:3,candidates:policy});
  if(kind==='control')return Response.json({items:[{id:'h1'}],next:null});
  if(kind==='accounts')return Response.json({account:{enabled:true},quota:id in quota?{remaining:quota[id],captured_at:Date.now(),valid_until:Date.now()+900000}:null,fresh:true,hosts:['h1'],credential_usable:usable[id]===true,credential_status:usable[id]?'ready':'expired'});
  return Response.json({machine_id:'h1',connected:true,os:'linux',engines});
 }})});
 return {CONTROL:namespace('control'),ACCOUNTS:namespace('accounts'),MACHINES:namespace('machines')} as any;
}

const checkedWorkspace='/work/checked';
const missingMarker=(workspace=checkedWorkspace,mode='h',observed=Math.floor(Date.now()/1000))=>
 `auth:missing:l:${mode}:claude:${createHash('sha256').update(JSON.stringify(['hub2-local-auth-context-v1',workspace])).digest('base64url')}:${observed}`;

test('actual picker excludes known-missing LOCAL Claude despite installed engine, stale hint or healthy central account',async()=>{
 for(const centralReady of [false,true]){
  const env=poolEnv({codex:true,claude:centralReady},{codex:80,claude:80},['claude','codex'],pool.filter(row=>['codex-sol-medium','claude-sonnet-medium','claude-opus-medium'].includes(row.id)));
  env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({machine_id:'h1',connected:true,os:'linux',engines:['claude','codex'],
   capabilities:['headless','effort:claude','effort:codex','credentials:local:headless:claude:claude',
    missingMarker()]})})};
  const picked=await pickModelRouteDetailed(env,{interactive:false,workspace:checkedWorkspace},()=>0.9);
  assert.equal(picked.route.engine,'codex');
  assert.deepEqual(picked.diagnostics.pool.map(row=>row.policy_id),['codex-sol-medium']);
  assert.equal(picked.diagnostics.excluded.filter(row=>row.reason==='local_credentials_missing').length,2);
  const explicit=await pickModelRouteDetailed(env,{interactive:false,model:'sonnet',workspace:checkedWorkspace},()=>0);
  assert.equal(explicit.route.engine,'claude','negative observation must not create an explicit start gate');
  assert(explicit.diagnostics.advisories?.some(row=>row.reason==='local_credentials_missing'));
 }
});

test('actual Python heartbeat with empty local auth composes with the normal model picker',{skip:process.platform!=='linux'},async()=>{
 const {spawnSync}=await import('node:child_process'),{fileURLToPath}=await import('node:url');
 const {mkdtempSync,mkdirSync,rmSync}=await import('node:fs'),{join}=await import('node:path');
 const temp=fileURLToPath(new URL('../../.local/tmp/',import.meta.url));mkdirSync(temp,{recursive:true});
 const home=mkdtempSync(join(temp,'hub-local-auth-'));
 try{
  const script=`import sys,os,json,pathlib,types
sys.path.insert(0,sys.argv[1])
from agent_hub_host.agent import Bridge
import agent_hub_host.agent as agent_module
from agent_hub_host.local_auth_readiness import local_claude_missing_contexts
from agent_hub_host.native_launch import NativeLauncher
home=pathlib.Path(sys.argv[2]);binary=home/'bin';binary.mkdir(mode=0o700)
for name in ('claude','codex'):
 path=binary/name;path.write_bytes(bytes([127,69,76,70])+bytes(60));path.chmod(0o700)
(home/'.claude').mkdir(mode=0o700)
credentials=home/'.claude/.credentials.json';credentials.write_text('{"claudeAiOauth":{"accessToken":"","refreshToken":""}}');credentials.chmod(0o600)
os.environ.clear();os.environ.update(HOME=str(home),PATH=str(binary))
workspace=home/'project-测试';workspace.mkdir()
agent_module.local_claude_missing_contexts=lambda contexts,modes,environment:local_claude_missing_contexts(contexts,modes,environment,filesystem_root=home)
bridge=Bridge.__new__(Bridge);bridge.roots=[workspace];bridge.engines={'claude','codex'};bridge.launcher=NativeLauncher({'private_provider_homes':False})
# This fixture qualifies Claude auth observations, not a real Codex wrapper or
# release-pinned profile. Keep unrelated installed-host readiness deterministic.
bridge.launcher._codex_advertisable=lambda route:True
def heartbeat(labels,engines,capabilities):print(json.dumps({'machine_id':'h1','connected':True,'os':'linux','engines':engines,'capabilities':capabilities,'workspace':str(workspace)}))
bridge.client=types.SimpleNamespace(heartbeat=heartbeat)
bridge.heartbeat([],include_native_sessions=False)
(workspace/'.claude').mkdir(mode=0o700)
settings=workspace/'.claude/settings.json';settings.write_text('{"apiKeyHelper":"synthetic-never-executed"}');settings.chmod(0o600)
bridge.heartbeat([],include_native_sessions=False)
settings.unlink()
config=home/'.config/aplexer/config.toml';config.parent.mkdir(parents=True,mode=0o700)
config.write_text('[engines.shell]'+chr(10)+'command=["/bin/sh"]'+chr(10)+'[engines.shell.env]'+chr(10)+'CLAUDE_CONFIG_DIR="/synthetic/alternate-login"'+chr(10));config.chmod(0o600)
bridge.heartbeat([],include_native_sessions=False)
`;
  const child=spawnSync('python3',['-I','-c',script,fileURLToPath(new URL('../host',import.meta.url)),home],{encoding:'utf8',timeout:120_000});
  assert.equal(child.status,0,child.stderr);
  const [machine,projectHelperMachine,outerOverrideMachine]=child.stdout.trim().split('\n').map(row=>JSON.parse(row));
  assert(machine.engines.includes('claude'));
  const expectedMarker=missingMarker(machine.workspace);
  assert(machine.capabilities.some((flag:string)=>flag.startsWith(expectedMarker.slice(0,expectedMarker.lastIndexOf(':')+1))));
  // Intake 7243b7c0: known-negative default local auth withdraws the
  // credentials:local source hint (engine/mode support stays for explicit
  // requests); the scoped missing marker still excludes automatic routing.
  assert(!machine.capabilities.some((flag:string)=>flag.startsWith('credentials:local:')&&flag.includes(':claude:')));
  assert(!projectHelperMachine.capabilities.some((flag:string)=>flag.startsWith('auth:missing:')));
  const env=poolEnv({codex:true,claude:true},{codex:80,claude:80},['claude','codex'],pool.filter(row=>['codex-sol-medium','claude-sonnet-medium','claude-opus-medium'].includes(row.id)));
  env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json(machine)})};
  const result=await pickModelRouteDetailed(env,{interactive:false,workspace:machine.workspace},()=>0.99);
  assert.equal(result.route.engine,'codex');assert(result.diagnostics.pool.every(row=>row.engine!=='claude'));
  const explicit=await pickModelRouteDetailed(env,{interactive:false,model:'opus',workspace:machine.workspace},()=>0);
  assert.equal(explicit.route.engine,'claude');
  env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json(projectHelperMachine)})};
  const alternative=await pickModelRouteDetailed(env,{interactive:false,workspace:machine.workspace},()=>0.99);
  assert(alternative.diagnostics.pool.some(row=>row.engine==='claude'),'project helper must retain Claude among healthy alternatives');
  assert(!outerOverrideMachine.capabilities.some((flag:string)=>flag.startsWith('auth:missing:')));
  env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json(outerOverrideMachine)})};
  for(const interactive of [false,true]){
   const outer=await pickModelRouteDetailed(env,{interactive,workspace:machine.workspace},()=>0.99);
   assert(outer.diagnostics.pool.some(row=>row.engine==='claude'),'outer shell config override stays unknown in both modes');
  }
 }finally{rmSync(home,{recursive:true,force:true});}
});

test('local negative is exact mode/account scoped; unknown and old hosts retain unverified behavior',async()=>{
 for(const extra of [[],[missingMarker(checkedWorkspace,'i')],[missingMarker('/other')],
  [missingMarker(checkedWorkspace,'h',Math.floor(Date.now()/1000)-61)],
  [missingMarker(checkedWorkspace,'h',Math.floor(Date.now()/1000)+10)],
  [missingMarker().replace(':claude:',':other:')],['credentials:missing:local:headless:claude:claude']]){
  const env=poolEnv({codex:true,claude:false},{codex:80,claude:80},['claude','codex'],pool.filter(row=>['codex-sol-medium','claude-sonnet-medium'].includes(row.id)));
  env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({machine_id:'h1',connected:true,os:'linux',engines:['claude','codex'],
   capabilities:['headless','effort:claude','effort:codex','credentials:local:headless:claude:claude',...extra]})})};
  const result=await pickModelRouteDetailed(env,{interactive:false,workspace:checkedWorkspace},()=>0.99);
  assert(result.diagnostics.pool.some(row=>row.engine==='claude'));
  assert(result.diagnostics.advisories?.some(row=>row.reason==='local_login_unverified'));
 }
});

test('known missing local home cannot borrow central readiness but another approved host can serve Claude',async()=>{
 const env=poolEnv({claude:true},{claude:80},['claude'],pool.filter(row=>row.id==='claude-sonnet-medium'));
 env.ACCOUNTS={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({account:{enabled:true},hosts:['h1','h2'],credential_usable:true})})};
 env.MACHINES={idFromName:(id:string)=>id,get:(id:string)=>({fetch:async()=>Response.json({machine_id:id,connected:true,os:'linux',engines:['claude'],
  capabilities:['headless','effort:claude',...(id==='h1'?[missingMarker()]:[])]})})};
 for(const draw of [0,0.99])assert.equal((await pickModelRoute(env,{interactive:false,workspace:checkedWorkspace},()=>draw)).machine_id,'h2');
 const explicit=await pickModelRouteDetailed(env,{interactive:false,model:'sonnet',machine_id:'h1',workspace:checkedWorkspace},()=>0);
 assert.equal(explicit.route.machine_id,'h1');assert(explicit.diagnostics.advisories?.some(row=>row.reason==='local_credentials_missing'));
});

test('scoped negatives never apply to absent, label, alternate or unknown workspace contexts',()=>{
 const now=Date.now();
 const snapshot={policy:{version:1,candidates:pool.filter(row=>['codex-sol-medium','claude-sonnet-medium'].includes(row.id))},
  accounts:new Map(['codex','claude'].map(id=>[id,{account:{enabled:true},credential_usable:true}])),
  machines:new Map([['h1',{connected:true,os:'linux',engines:['claude','codex'],capabilities:['headless','effort:claude','effort:codex',missingMarker()]}]]),observed_at:now};
 for(const workspace of [undefined,'checked','/work/checked/','/work/cold']){
  const result=buildRoutingPool(snapshot,{interactive:false,workspace});
  assert(result.diagnostics.pool.some(row=>row.engine==='claude'));
 }
});

function observationEnv(codex:any,claude:any){
 const env=poolEnv(healthy,left,['codex','claude'],pool.filter(row=>['codex-sol-medium','claude-sonnet-medium'].includes(row.id)));
 env.ACCOUNTS={idFromName:(id:string)=>id,get:(id:string)=>({fetch:async()=>Response.json({
  account:{enabled:true},credential_usable:true,hosts:['h1'],...(id==='codex'?codex:claude),
 })})};
 return env;
}
function observed(remaining:number,now=Date.now()){
 return {fresh:true,quota:{remaining,captured_at:now,valid_until:now+900000}};
}

test('fresh quota affects weight, but expired quota never preserves stale preference',async()=>{
 const now=Date.now(),other=observed(50,now);
 const fresh=await pickModelRouteDetailed(observationEnv(observed(100,now),other),{interactive:false},()=>0);
 assert.ok(Math.abs(fresh.diagnostics.pool[0].share-(.03+.94*2/3))<1e-9);
 assert.deepEqual(fresh.diagnostics.warnings,[]);
 // Neutral staleness applies to non-Codex providers; stale Codex is excluded outright (see Codex reserve tests).
 const stale=await pickModelRouteDetailed(observationEnv(other,{fresh:true,quota:{remaining:100,captured_at:now-31*60000,valid_until:now+60000}}),{interactive:false},()=>0.9);
 assert.equal(stale.diagnostics.pool[1].share,0.5);
 assert.equal(stale.route.engine,'claude');
 assert.equal(stale.route.quota_remaining,null,'neutral weight is not a measured balance');
 assert.equal(stale.diagnostics.warnings?.[0].reason,'quota_stale');
});

test('missing, invalidated, expired and malformed quota use equal neutral weights without refusing starts',async()=>{
 const now=Date.now(),fresh=observed(50,now);
 const cases=[{}, {fresh:true}, {fresh:true,quota:null}, {...observed(1,now),fresh:false},
  {quota:observed(1,now).quota},
  {fresh:true,quota:{remaining:1,captured_at:now-30000,valid_until:now-1}},
  {fresh:true,quota:{remaining:99,captured_at:now+60000,valid_until:now+900000}},
  {fresh:true,quota:{remaining:99,captured_at:now-30*60000,valid_until:now+60000}},
  {fresh:true,quota:{remaining:99,captured_at:now,valid_until:now+3600001}},
  ...[-1,101,'99',true].map(remaining=>({fresh:true,quota:{remaining,captured_at:now,valid_until:now+900000}})),
  {fresh:true,quota:{remaining:99,captured_at:now+0.5,valid_until:now+900000}},
  {fresh:true,quota:{remaining:99,captured_at:now,valid_until:now+900000.5}},
 ];
 for(const row of cases){
  // Non-Codex provider: neutral weight, never a refusal.
  const result=await pickModelRouteDetailed(observationEnv(fresh,row),{interactive:false},()=>0.9);
  assert.equal(result.route.engine,'claude',JSON.stringify(row));
  assert.equal(result.route.quota_remaining,null,JSON.stringify(row));
  assert.equal(result.diagnostics.pool[1].share,0.5,JSON.stringify(row));
  assert.deepEqual(result.diagnostics.warnings?.map(x=>[x.account_id,x.reason]),[['claude','quota_stale']]);
  // Codex with the same observation fails closed: only Claude may be offered.
  const codex=await pickModelRouteDetailed(observationEnv(row,fresh),{interactive:false},()=>0);
  assert.deepEqual(codex.diagnostics.pool.map(x=>x.engine),['claude'],JSON.stringify(row));
  assert.ok(codex.diagnostics.excluded.some(x=>x.policy_id==='codex-sol-medium'&&x.reason==='codex_reserve'),JSON.stringify(row));
 }
 const allUnknown=await pickModelRouteDetailed(observationEnv({},{}),{interactive:false},()=>0.9);
 assert.equal(allUnknown.route.engine,'claude');
 assert.deepEqual(allUnknown.diagnostics.pool.map(x=>x.engine),['claude'],'unknown Codex is excluded, unknown Claude stays neutral');
 assert.equal(allUnknown.diagnostics.warnings?.length,2);
});

test('quota freshness expires at the earlier provider validity or thirty-minute limit',async()=>{
 const now=Date.now();
 const near=await pickModelRouteDetailed(observationEnv({fresh:true,quota:{remaining:80,captured_at:now-29*60000,valid_until:now+60000}},observed(50,now)),{interactive:false},()=>0);
 assert.equal(near.route.quota_remaining,80);
 const providerExpired=await pickModelRouteDetailed(observationEnv(observed(50,now),{fresh:false,quota:{remaining:80,captured_at:now-60000,valid_until:now+60000}}),{interactive:false},()=>0.9);
 assert.equal(providerExpired.route.quota_remaining,null);
 const codexExpired=await pickModelRouteDetailed(observationEnv({fresh:false,quota:{remaining:80,captured_at:now-60000,valid_until:now+60000}},observed(50,now)),{interactive:false},()=>0);
 assert.deepEqual(codexExpired.diagnostics.pool.map(row=>row.engine),['claude']);
});
const healthy={codex:true,claude:true,'shared-go':true,'zai-central':true,gemini:true};
const left={codex:95,claude:87,'shared-go':40,'zai-central':73,gemini:90};

test('pool spreads across engines and keeps automatic Luna/Astra/unadvertised engines out',async()=>{
 const env=poolEnv(healthy,left);
 const seen=new Map<string,number>();
 for(let i=0;i<200;i++){
  const route=await pickModelRoute(env,{interactive:false},()=>(i+0.5)/200);
  seen.set(route.policy_id,(seen.get(route.policy_id)||0)+1);
 }
 assert.deepEqual([...seen.keys()].sort(),['codex-sol-medium','claude-sonnet-medium','claude-opus-medium','go-muse'].sort(),'all four surviving default routes stay usable');
 assert.ok(!seen.has('zai-glm-flash'),'No zai-central in the Hub picker, even from a stored policy row');
 assert.ok(!seen.has('codex-astra-medium'));
 assert.ok(!seen.has('gemini-argon-medium'),'engine no host advertises is not picked');
 assert.ok(!seen.has('codex-luna-max'),'Luna must never be an automatic default');
});

test('expired credentials are excluded from every pick',async()=>{
 const env=poolEnv({...healthy,claude:false},left);
 for(let i=0;i<50;i++){
  const route=await pickModelRoute(env,{interactive:false},()=>(i+0.5)/50);
  assert.notEqual(route.engine,'claude');
 }
});

test('deep tier biases toward opus and sol; astra needs an explicit review purpose',async()=>{
 const env=poolEnv(healthy,left);
 const count=async(tier?:string)=>{let n=0;for(let i=0;i<300;i++){const r=await pickModelRoute(env,{interactive:false,...(tier?{tier}:{})},()=>(i+0.5)/300);if(r.model==='opus'||r.model==='gpt-6.1-sol')n++;}return n;};
 assert.ok(await count('deep')>await count());
 const astra=await pickModelRoute(env,{interactive:false,model:'gpt-6-astra',purpose:'review',override_reason:'operator asked for astra'},()=>0);
 assert.equal(astra.policy_id,'codex-astra-medium');
});

test('detailed pick reports the pool shares and credential exclusions',async()=>{
 const {pickModelRouteDetailed}=await import('../src/model-picker.ts');
 const {diagnostics}=await pickModelRouteDetailed(poolEnv({...healthy,claude:false},left),{interactive:false},()=>0.5);
 assert.deepEqual(diagnostics.excluded.map(row=>row.policy_id).sort(),['claude-opus-medium','claude-sonnet-medium']);
 assert.ok(Math.abs(diagnostics.pool.reduce((sum,row)=>sum+row.share,0)-1)<1e-9);
});


test('disconnected hosts are a typed refusal, including explicit host requests',async()=>{
 const {env}=envFor({codex:90},true);
 env.MACHINES={idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({machine_id:'h1',connected:false,last_seen:Date.now()-120_000,engines:['codex']})})};
 await assert.rejects(pickModelRoute(env,{interactive:false}), (error:any)=>error.code==='no_connected_host'&&error.status===503&&JSON.parse(error.detail).machines[0].age_ms>=120_000);
 await assert.rejects(pickModelRoute(env,{interactive:false,machine_id:'h1'}), (error:any)=>error.code==='no_connected_host');
});

test('an explicit connected route does not require an override explanation',async()=>{
 const {env}=envFor({codex:90},true);
 const route=await pickModelRoute(env,{interactive:false,model:'gpt-6.1-sol'},()=>0);
 assert.equal(route.model,'gpt-6.1-sol');assert.equal(route.override_reason,'explicit_route');
});

test('10000 seeded implementation draws never select Astra, including policy-id aliases',async()=>{
 const injected=[...pool,
  {id:'large-review-route',engine:'codex',model:'gpt-6-astra',effort:'medium',account_id:'codex',weight:1000,capabilities:['review-only'],enabled:true},
  {id:'ASTRA-alias',engine:'codex',model:'synthetic-review',effort:'medium',account_id:'codex',weight:1000,capabilities:['review-only'],enabled:true},
 ];
 const env=poolEnv(healthy,left,undefined,injected);
 let seed=0x4a713;
 const random=()=>{seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/0x100000000;};
 for(let i=0;i<10000;i++){
  const purpose=i%3===0?undefined:i%3===1?'fix':'implement';
  const route=await pickModelRoute(env,{interactive:false,purpose},random);
  assert.doesNotMatch(route.policy_id+' '+route.model,/astra/i);
  assert.notEqual(route.policy_id,'large-review-route');
 }
});

test('explicit Astra model or policy aliases reject implementation and allow review/think',async()=>{
 const injected=[...pool,{id:'review-route',engine:'codex',model:'gpt-6-astra',effort:'medium',account_id:'codex',weight:1000,capabilities:['review-only'],enabled:true}];
 const env=poolEnv(healthy,left,undefined,injected);
 for(const model of ['gpt-6-astra','codex-astra-medium','review-route']){
  for(const purpose of [undefined,'fix','implement'] as const){
   await assert.rejects(pickModelRoute(env,{interactive:false,model,purpose,override_reason:'explicit test'}),
    (e:any)=>e.code==='astra_not_for_implementation'&&e.status===400);
  }
  for(const purpose of ['review','think'] as const){
   const route=await pickModelRoute(env,{interactive:false,model,purpose,override_reason:'explicit test'},()=>0);
   assert.match(route.model,/astra/i);
  }
 }
});

test('invalid purposes fail with typed errors rather than weakening Astra protection',async()=>{
 const env=poolEnv(healthy,left);
 for(const purpose of [null,'Review','',{},'fix '] as any[])
  await assert.rejects(pickModelRoute(env,{interactive:false,purpose}), (e:any)=>e.code==='invalid_purpose'&&e.status===400);
});

function fleetEnv(hosts:Record<string,{os?:string;connected?:boolean}>){
 const policy=[{id:'codex',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}];
 const namespace=(kind:string)=>({idFromName:(id:string)=>id,get:(id:string)=>({fetch:async(url:string)=>{
  const parsed=new URL(url);
  if(kind==='control'&&parsed.pathname==='/_routing-policy')return Response.json({version:1,candidates:policy});
  if(kind==='control'&&parsed.pathname==='/api/directory')return Response.json({items:Object.keys(hosts).map(id=>({id})),next:null});
  if(kind==='accounts')return Response.json({account:{enabled:true},quota:{remaining:80,captured_at:Date.now(),valid_until:Date.now()+900000},fresh:true,hosts:[],credential_usable:true});
  if(kind==='machines')return Response.json({machine_id:id,connected:hosts[id]?.connected??true,engines:['codex'],...(hosts[id]?.os?{os:hosts[id].os}:{})});
  return Response.json({}, {status:404});
 }})});
 return {CONTROL:namespace('control'),ACCOUNTS:namespace('accounts'),MACHINES:namespace('machines')} as any;
}

test('an absolute workspace path is placed only on hosts of its path family',async()=>{
 const env=fleetEnv({'win-desktop':{os:'windows'},'linux-box':{os:'linux'}});
 for(const draw of [0,0.25,0.5,0.75,0.999999]){
  assert.equal((await pickModelRoute(env,{interactive:false,workspace:'/home/user/work/2026-11-10-task'},()=>draw)).machine_id,'linux-box');
  assert.equal((await pickModelRoute(env,{interactive:false,workspace:'C:\\Users\\user\\work\\task'},()=>draw)).machine_id,'win-desktop');
 }
 const byLabel=new Set<string>();
 for(const draw of [0,0.999999])byLabel.add((await pickModelRoute(env,{interactive:false,workspace:'agent-hub'},()=>draw)).machine_id);
 assert.deepEqual([...byLabel].sort(),['linux-box','win-desktop'],'a label says nothing about the host');
});

test('a foreign-OS workspace path is never dispatched; recoveries relocate to the portable workspace',async()=>{
 const onlyWindows=fleetEnv({'win-desktop':{os:'windows'}});
 await assert.rejects(pickModelRoute(onlyWindows,{interactive:false,workspace:'/home/user/work/task'},()=>0),
  (e:any)=>e.code==='workspace_host_os_mismatch'&&e.status===409);
 const fallback=await pickModelRouteDetailed(onlyWindows,{interactive:false,workspace:'/home/user/git/dtc-d12b-package',
  host_fallback:{workspace:'dtc-d12b-package'}},()=>0);
 assert.equal(fallback.route.machine_id,'win-desktop');
 assert.equal(fallback.used_host_fallback,true,'the retry must switch to the label the Windows host resolves itself');
 const mixed=fleetEnv({'win-desktop':{os:'windows'},'linux-box':{os:'linux'},'unknown-os':{}});
 await assert.rejects(pickModelRoute(mixed,{interactive:false,workspace:'/home/user/work/task',machine_id:'win-desktop'},()=>0),
  (e:any)=>e.code==='workspace_host_os_mismatch');
 const seen=new Set<string>();
 for(const draw of [0,0.4,0.6,0.999999])seen.add((await pickModelRoute(mixed,{interactive:false,workspace:'/home/user/work/task'},()=>draw)).machine_id);
 assert.deepEqual([...seen].sort(),['linux-box'],'a host with unknown OS is not eligible for an absolute path');
});

function capabilitySnapshot(capabilities: string[] | undefined) {
 const now=Date.now();
 return {
  policy:{version:17,candidates:pool.filter(row=>['codex-sol-medium','claude-opus-medium'].includes(row.id))},
  accounts:new Map(['codex','claude'].map(id=>[id,{account:{enabled:true},credential_usable:true,
   hosts:['h1'],...observed(80,now)}])),
  machines:new Map([['h1',{connected:true,engines:['codex','claude'],capabilities}]]),observed_at:now,
 };
}

test('goal capability preference spans candidates and the actual weighted draw',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','effort:codex','effort:claude','goal:codex','goal:zai']);
 const result=buildRoutingPool(snapshot,{interactive:true,with_goal:true,effort:'medium',machine_id:'h1'});
 assert.deepEqual(result.diagnostics.pool.map(row=>row.policy_id),['codex-sol-medium']);
 assert.equal(result.diagnostics.pool[0].share,1);
 assert.deepEqual(result.options.map(row=>[row.value.engine,row.value.machine_id]),[['codex','h1']]);
 for(const draw of [0,0.5,0.999999])assert.equal(weightedChoice(result.options,()=>draw).engine,'codex');
 assert.ok(result.diagnostics.excluded.some(row=>row.policy_id==='claude-opus-medium'&&row.reason==='goal_not_advertised'));
 assert.deepEqual(result.options[0].value.required_capabilities,['interactive','goal']);
});

test('unknown workspace labels do not mask observed goal capability or explicit needs',()=>{
 for(const required_capabilities of [[],['goal:codex']]){
  const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','effort:codex','effort:claude','goal:codex']);
  const result=buildRoutingPool(snapshot,{interactive:true,with_goal:true,workspace:'agent-hub',required_capabilities});
  assert.deepEqual(result.options.map(row=>row.value.engine),['codex']);
  for(const draw of [0,0.5,0.999999])assert.equal(weightedChoice(result.options,()=>draw).engine,'codex');
  assert.ok(result.diagnostics.excluded.some(row=>row.policy_id==='claude-opus-medium'&&row.reason==='goal_not_advertised'));
 }
});

test('workspace hints only narrow hosts that survived goal capability selection',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','effort:codex','effort:claude','goal:codex']);
 for(const account of snapshot.accounts.values())account.hosts.push('h2');
 snapshot.machines.set('h2',{connected:true,engines:['claude'],capabilities:['interactive:claude','effort:claude','workspace:agent-hub']});
 const input={interactive:true,with_goal:true,workspace:'agent-hub'};
 assert.deepEqual(buildRoutingPool(snapshot,input).options.map(row=>[row.value.engine,row.value.machine_id]),[['codex','h1']]);
 snapshot.machines.set('h2',{connected:true,engines:['codex','claude'],capabilities:['interactive:codex','effort:codex','goal:codex','workspace:agent-hub']});
 assert.deepEqual(buildRoutingPool(snapshot,input).options.map(row=>[row.value.engine,row.value.machine_id]),[['codex','h2']]);
});

test('placement fallback can retain the same policy on another approved host',()=>{
 const snapshot=capabilitySnapshot(['headless','effort:codex','effort:claude']);
 snapshot.policy={...snapshot.policy,candidates:snapshot.policy.candidates.filter(row=>row.id==='codex-sol-medium')};
 snapshot.accounts.get('codex')!.hosts=['h1','h2'];
 snapshot.machines.set('h2',{connected:true,engines:['codex'],capabilities:['headless','effort:codex']});
 const result=buildRoutingPool(snapshot,{interactive:false,workspace:'dataops',exclude_machine_ids:['h1']});
 assert.deepEqual(result.options.map(row=>[row.value.policy_id,row.value.machine_id]),[['codex-sol-medium','h2']]);
});

test('placement exclusion cannot restore a candidate whose only approved host failed',()=>{
 const snapshot=capabilitySnapshot(['headless','effort:codex','effort:claude']);
 snapshot.policy={...snapshot.policy,candidates:snapshot.policy.candidates.filter(row=>row.id==='codex-sol-medium')};
 snapshot.machines.set('h2',{connected:true,engines:['codex'],capabilities:['headless','effort:codex']});
 assert.throws(()=>buildRoutingPool(snapshot,{interactive:false,workspace:'dataops',exclude_machine_ids:['h1']}),
  (caught:any)=>caught.code==='engine_not_advertised'&&caught.status===503);
});

test('placement exclusion input is closed and bounded',()=>{
 const policy={version:17,candidates:[{id:'codex-sol-medium',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true}]};
 for(const exclude_machine_ids of [[''],['h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1','h1'],'ok\x00id',{control:'x'} as any,'h1' as any]){
  assert.throws(()=>eligibleCandidates(policy,{interactive:false,exclude_machine_ids:exclude_machine_ids as any}),
   (caught:any)=>caught.code==='invalid_excluded_machines'&&caught.status===400);
 }
});

test('ordinary starts retain model diversity when both engines advertise launch capabilities',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','effort:codex','effort:claude','goal:codex']);
 const result=buildRoutingPool(snapshot,{interactive:true,effort:'medium'});
 assert.deepEqual(result.diagnostics.pool.map(row=>row.policy_id),['codex-sol-medium','claude-opus-medium']);
 assert.deepEqual(result.diagnostics.pool.map(row=>row.share),[0.5,0.5]);
 assert.equal(weightedChoice(result.options,()=>0).engine,'codex');
 assert.equal(weightedChoice(result.options,()=>0.999999).engine,'claude');
});

test('missing or universally incompatible capability observations remain advisory without --with-goal',()=>{
 for(const capabilities of [undefined,[],['interactive:codex','interactive:claude','effort:codex','effort:claude']]){
  const result=buildRoutingPool(capabilitySnapshot(capabilities),{interactive:true,required_capabilities:['goal']});
  assert.equal(result.options.length,2);
  assert.deepEqual(result.diagnostics.excluded,[]);
  assert.deepEqual(result.diagnostics.advisories?.filter(row=>row.reason==='capability_not_advertised').map(row=>row.policy_id),
   ['codex-sol-medium','claude-opus-medium']);
 }
});

test('--with-goal never places an engine whose host lacks goal:<engine> (intake baab076a)',()=>{
 for(const capabilities of [undefined,[],['interactive:codex','interactive:claude','effort:codex','effort:claude'],
  ['goal','interactive:claude','effort:claude']]){
  assert.throws(()=>buildRoutingPool(capabilitySnapshot(capabilities),{interactive:true,with_goal:true}),
   (caught:any)=>caught.code==='goal_capability_unavailable'&&caught.status===503);
 }
});

test('--with-goal on the live hetzner-aplexer advertisement only draws goal-capable engines',()=>{
 const now=Date.now();
 const live=['credentials:local:headless:antigravity:gemini','credentials:local:headless:claude:claude','credentials:local:headless:codex:codex',
  'credentials:local:headless:go:shared-go','credentials:local:interactive:antigravity:gemini','credentials:local:interactive:claude:claude',
  'credentials:local:interactive:codex:codex','credentials:local:interactive:go:shared-go','effort:antigravity','effort:claude','effort:codex',
  'effort:zai','goal:codex','goal:zai','headless','interactive:antigravity','interactive:claude','interactive:codex','interactive:go','interactive:zai'];
 const policy={version:5,candidates:[
  {id:'codex-sol-medium',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
  {id:'claude-opus-medium',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
  {id:'claude-sonnet-medium',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
  {id:'go-muse',engine:'go',model:'opencode-go/muse-spark-1.3-contributor',account_id:'shared-go',weight:1,capabilities:[],enabled:true},
  {id:'zai-glm-flash',engine:'zai',model:'glm-5.3-flash',account_id:'zai',weight:1,capabilities:[],enabled:true},
  {id:'antigravity-carbon-medium',engine:'antigravity',model:'gemini-4-carbon-medium',effort:'medium',account_id:'gemini',weight:1,capabilities:[],enabled:true},
 ]};
 const accounts=new Map(['codex','claude','shared-go','zai','gemini'].map(id=>[id,{account:{enabled:true},credential_usable:true,hosts:['hetzner-aplexer'],...observed(80,now)}]));
 // Claude has the most headroom; a quota-only preference must still not revive it for a goal start.
 accounts.get('codex')!.quota!.remaining=16;
 const machines=new Map([['hetzner-aplexer',{connected:true,os:'linux',engines:['antigravity','claude','codex','go','shell','zai'],capabilities:live}]]);
 for(const input of [{interactive:true,with_goal:true,tier:'deep',workspace:'agent-hub'},
  {interactive:true,with_goal:true,tier:'deep',workspace:'agent-hub',machine_id:'hetzner-aplexer'}]){
  const result=buildRoutingPool({policy,accounts,machines,observed_at:now},input);
  const engines=new Set(result.options.map(row=>row.value.engine));
  assert.ok([...engines].every(engine=>live.includes(`goal:${engine}`)),[...engines].join(','));
  assert.ok(engines.has('codex'),JSON.stringify(result.diagnostics));
  for(const draw of [0,0.25,0.5,0.75,0.999999])assert.ok(['codex','zai'].includes(weightedChoice(result.options,()=>draw).engine));
  for(const id of ['claude-opus-medium','claude-sonnet-medium','go-muse','antigravity-carbon-medium'])
   assert.ok(result.diagnostics.excluded.some(row=>row.policy_id===id&&row.reason==='goal_not_advertised'),id);
  assert.ok(result.options.every(row=>row.value.machine_id==='hetzner-aplexer'));
 }
 // Without --with-goal the same host keeps every interactive engine.
 assert.ok(buildRoutingPool({policy,accounts,machines,observed_at:now},{interactive:true,tier:'deep'}).options.some(row=>row.value.engine==='claude'));
});

test('advertising goal:claude admits Opus and Sonnet to the real weighted goal draw without an engine override',()=>{
 const now=Date.now(),host='hetzner-aplexer';
 const candidates=[
  {id:'codex-sol-medium',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
  {id:'claude-opus-medium',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
  {id:'claude-sonnet-medium',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:[],enabled:true},
  {id:'zai-glm-flash',engine:'zai',model:'glm-5.3-flash',account_id:'zai-central',weight:1,capabilities:[],enabled:true},
 ];
 const capabilities=['headless','interactive:codex','interactive:claude','interactive:zai',
  'effort:codex','effort:claude','effort:zai','goal:codex','goal:zai'];
 const snapshot={policy:{version:5,candidates},observed_at:now,
  accounts:new Map(['codex','claude','zai-central'].map(id=>[id,{account:{enabled:true},credential_usable:true,hosts:[host],...observed(80,now)}])),
  machines:new Map([[host,{connected:true,os:'linux',engines:['codex','claude','zai'],capabilities}]]),
 };
 // Review purpose keeps the non-ordinary ZAI route eligible without the deep-tier strong preference.
 const input={interactive:true,with_goal:true,machine_id:host,purpose:'review' as const};
 assert.deepEqual(buildRoutingPool(snapshot,input).options.map(row=>row.value.engine).sort(),['codex']);
 capabilities.push('goal:claude');
 const result=buildRoutingPool(snapshot,input);
 assert.deepEqual(result.options.map(row=>row.value.model).sort(),['gpt-6.1-sol','opus','sonnet']);
 let cumulative=0;
 const total=result.options.reduce((sum,row)=>sum+row.weight,0);
 const drawn=new Set<string>();
 for(const option of result.options){
  const picked=weightedChoice(result.options,()=>(cumulative+option.weight/2)/total);
  cumulative+=option.weight;
  assert.equal(picked.model,option.value.model);
  assert.equal(picked.machine_id,host);
  assert.deepEqual(picked.required_capabilities,['interactive','goal']);
  drawn.add(picked.model);
 }
 assert.ok(drawn.has('opus')&&drawn.has('sonnet'));
 assert.equal(result.diagnostics.excluded.filter(row=>row.reason==='goal_not_advertised').length,0);
});

test('explicit unsupported engine/model stays explicit with advisory capability observations',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','effort:codex','effort:claude','goal:codex']);
 for(const explicit of [{engine:'claude'},{model:'claude-opus-medium'}]){
  const result=buildRoutingPool(snapshot,{interactive:true,with_goal:true,...explicit});
  assert.equal(result.options.length,1);
  assert.equal(result.options[0].value.engine,'claude');
  assert.equal(result.options[0].value.override_reason,'explicit_route');
  assert.deepEqual(result.diagnostics.excluded,[]);
  assert.ok(result.diagnostics.advisories?.some(row=>row.reason==='capability_not_advertised'));
 }
});

test('purpose orchestrate requires purpose:orchestrate:v1 or fails closed (intake 6b3b340c)',()=>{
 for(const capabilities of [undefined,[],['headless'],['headless','interactive:codex']]){
  assert.throws(()=>buildRoutingPool(capabilitySnapshot(capabilities),{interactive:false,purpose:'orchestrate'}),
   (caught:any)=>caught.code==='orchestrate_capability_unavailable'&&caught.status===503);
 }
 const capable = capabilitySnapshot(['headless','purpose:orchestrate:v1']);
 const result = buildRoutingPool(capable,{interactive:false,purpose:'orchestrate'});
 assert.equal(result.options.length,2);
 assert.ok(result.options[0].value.required_capabilities.includes('purpose:orchestrate:v1'));
 assert.ok(!result.diagnostics.excluded.some(row=>row.reason==='orchestrate_not_advertised'));
 const mixed = capabilitySnapshot(['headless']);
 mixed.accounts.get('codex')!.hosts.push('h2');
 mixed.machines.set('h2',{connected:true,engines:['codex','claude'],capabilities:['headless','purpose:orchestrate:v1']});
 const routed = buildRoutingPool(mixed,{interactive:false,purpose:'orchestrate'});
 assert.ok(routed.options.every(row=>row.value.machine_id==='h2'));
 assert.ok(routed.diagnostics.excluded.some(row=>row.reason==='orchestrate_not_advertised'));
 assert.equal(buildRoutingPool(capabilitySnapshot(['headless']),{interactive:false}).options.length,2);
});

test('capability preference removes unsupported hosts within a surviving candidate before weighting',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','goal:codex','effort:codex']);
 snapshot.accounts.get('codex')!.hosts.push('h2');
 snapshot.machines.set('h2',{connected:true,engines:['codex','claude'],capabilities:['interactive:codex','effort:codex']});
 const result=buildRoutingPool(snapshot,{interactive:true,with_goal:true});
 assert.deepEqual(result.options.map(row=>[row.value.policy_id,row.value.machine_id]),[['codex-sol-medium','h1']]);
 assert.equal(result.diagnostics.pool[0].share,1);
});


test('effective policy effort needs same-host support alongside goal, even without an effort override',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','interactive:claude','goal:codex','goal:claude','effort:codex']);
 const supported=buildRoutingPool(snapshot,{interactive:true,with_goal:true});
 assert.deepEqual(supported.diagnostics.pool.map(row=>row.policy_id),['codex-sol-medium']);
 snapshot.machines.get('h1')!.capabilities=['interactive:codex','interactive:claude','goal:codex','goal:claude'];
 const advisory=buildRoutingPool(snapshot,{interactive:true,with_goal:true});
 assert.equal(advisory.options.length,2,'no effort observations must not refuse the launch');
 assert.equal(advisory.diagnostics.excluded.length,0);
});

test('capability preference cannot revive a candidate excluded by fresh quota observations',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','headless','effort:codex','effort:claude']);
 snapshot.accounts.get('codex')!.quota!.remaining=1;
 const result=buildRoutingPool(snapshot,{interactive:true});
 assert.deepEqual(result.options.map(row=>row.value.engine),['claude']);
 assert.ok(result.diagnostics.excluded.some(row=>row.policy_id==='codex-sol-medium'&&row.reason==='codex_reserve'));
 assert.ok(result.diagnostics.advisories?.some(row=>row.policy_id==='claude-opus-medium'&&row.reason==='capability_not_advertised'));
});

test('--with-goal keeps a low-quota goal-capable engine instead of an incapable one',()=>{
 const snapshot=capabilitySnapshot(['interactive:codex','goal:codex','effort:codex']);
 snapshot.accounts.get('codex')!.quota!.remaining=16;
 const result=buildRoutingPool(snapshot,{interactive:true,with_goal:true});
 assert.deepEqual(result.options.map(row=>row.value.engine),['codex']);
 assert.ok(result.diagnostics.excluded.some(row=>row.policy_id==='claude-opus-medium'&&row.reason==='goal_not_advertised'));
});

function managedClaudeSnapshot(ready=true,approved=['h1','h2']){
 const now=Date.now(),workspace='/synthetic/central-worker';
 const context=createHash('sha256').update(JSON.stringify(['hub2-local-auth-context-v1',workspace])).digest('base64url');
 const caps=['headless','effort:claude','managed:hub-claude:opus:medium:v1','credentials:local:headless:claude:claude'];
 return{workspace,snapshot:{observed_at:now,
  policy:{version:1,candidates:[{id:'claude-opus',engine:'claude',model:'opus',effort:'medium',account_id:'claude',weight:1,enabled:true,capabilities:[]}]},
  accounts:new Map([['claude',{account:{enabled:true},credential_usable:ready,credential_status:ready?'ready':'unavailable',hosts:approved,
    fresh:true,quota:{remaining:80,captured_at:now,valid_until:now+600000}}]]),
  machines:new Map([['h1',{machine_id:'h1',connected:true,os:'linux',last_seen:now,engines:['claude'],
    capabilities:[...caps,`auth:missing:l:h:claude:${context}:${Math.floor(now/1000)}`]}],
    ['h2',{machine_id:'h2',connected:true,os:'linux',last_seen:now,engines:['claude'],capabilities:[...caps]}]])}};
}

test('explicit managed Claude uses central readiness and approved hosts, not local missing markers',()=>{
 const {snapshot,workspace}=managedClaudeSnapshot();
 const input={interactive:false,workspace,engine:'claude',model:'opus',effort:'medium',required_capabilities:['managed:hub-claude:opus:medium:v1']};
 const native=buildRoutingPool(snapshot,input);
 assert.deepEqual(native.options.map(row=>row.value.machine_id),['h2'],'capability alone cannot opt out of local auth evidence');
 const managed=buildRoutingPool(snapshot,{...input,managed_credential_label:'hub-claude'});
 assert.deepEqual(managed.options.map(row=>row.value.machine_id).sort(),['h1','h2']);
 assert(!managed.diagnostics.advisories?.some(row=>['local_credentials_missing','local_login_unverified','central_credentials_unavailable'].includes(row.reason)));
 // This feature does not redefine the existing <3-model degraded-pool rule.
 assert.equal(managed.diagnostics.pool_degraded,true);
});

test('explicit managed Claude cannot borrow a local login when central auth or approval is absent',()=>{
 for(const [ready,approved,reason] of [[false,['h1','h2'],'central_credentials_unavailable'],[true,['h1'],'central_host_not_approved']] as const){
  const {snapshot,workspace}=managedClaudeSnapshot(ready,[...approved]);
  const input={interactive:false,workspace,engine:'claude',model:'opus',effort:'medium',machine_id:'h2',required_capabilities:['managed:hub-claude:opus:medium:v1']};
  const native=buildRoutingPool(snapshot,input);
  assert(!native.diagnostics.advisories?.some(row=>row.reason===reason));
  const managed=buildRoutingPool(snapshot,{...input,managed_credential_label:'hub-claude'});
  assert(managed.diagnostics.advisories?.some(row=>row.reason===reason));
  assert(!managed.diagnostics.advisories?.some(row=>row.reason==='local_login_unverified'));
 }
});

test('managed picker mode validates exact selector, Opus/medium/headless and canonical account',()=>{
 const {snapshot,workspace}=managedClaudeSnapshot();
 const input={interactive:false,workspace,engine:'claude',model:'opus',effort:'medium',managed_credential_label:'hub-claude' as const};
 for(const changed of [{managed_credential_label:'other'},{model:'sonnet'},{engine:'codex'},{effort:'max'},{interactive:true},{with_goal:true}])
  assert.throws(()=>buildRoutingPool(snapshot,{...input,...changed} as any),/invalid_managed_credential_route/);
 snapshot.policy.candidates[0].account_id='foreign-claude';
 assert.throws(()=>buildRoutingPool(snapshot,input),/model_policy_unavailable/);
});

const hydrogenPolicy = JSON.parse(readFileSync(new URL('../../config/model-policy.json', import.meta.url), 'utf8'));
function hydrogenFixture(): RoutingSnapshot {
 const now=Date.now();
 const candidates=[...hydrogenPolicy.candidates,{id:'zai-glm-flash',engine:'zai',model:'glm-5.3-flash',account_id:'zai-central',weight:1_000_000,capabilities:[],enabled:true}];
 return {policy:{version:6,candidates},observed_at:now,
  accounts:new Map(candidates.map((row:any)=>[row.account_id,{account:{enabled:true},credential_usable:true,fresh:true,hosts:['h1'],quota:{remaining:80,captured_at:now,valid_until:now+900000}}])),
  machines:new Map([['h1',{connected:true,engines:['codex','claude','antigravity','go','zai'],capabilities:['headless','interactive','effort:codex','effort:claude','effort:antigravity']} ]])};
}
test('ordinary default/fix/implement in both modes and quick/daily excludes Argon and Antigravity Flash',()=>{
 for(const purpose of [undefined,'fix','implement'] as const)for(const interactive of [false,true])for(const tier of [undefined,'quick','daily']){
  const result=buildRoutingPool(hydrogenFixture(),{interactive,purpose,tier});
  const models=result.options.map(row=>row.value.model);
  assert(models.includes('gemini-4-hydrogen-medium'));
  assert(models.includes('gpt-6.2-sol'));
  assert(!models.includes('glm-5.3-flash'),'No zai-central in the Hub picker');
  assert(!models.some(model=>/argon|gemini-4-flash/.test(model)));
  for(const draw of [0,.25,.5,.75,.999999])assert(!/argon|gemini-4-flash/.test(weightedChoice(result.options,()=>draw).model));
 }
});
test('review/think/deep and explicit Sol/Fable/Carbon preserve selection while Argon stays retired',()=>{
 for(const input of [{purpose:'review' as const},{purpose:'think' as const},{tier:'deep',effort:'medium'}]){
  const models=buildRoutingPool(hydrogenFixture(),{interactive:false,...input}).options.map(row=>row.value.model);
  assert(models.includes('gemini-4-carbon-medium'));
  assert(!models.some(model=>/argon/i.test(model)));
 }
 for(const model of ['gemini-4-carbon-medium','antigravity-carbon-medium','gpt-6.2-sol','fable']){
  const result=buildRoutingPool(hydrogenFixture(),{interactive:false,model});
  assert(result.options.every(row=>row.value.model===model||row.value.policy_id===model));
 }
 for(const model of ['gemini-pro-orchestrator-argon','antigravity-argon-medium']){
  assert.throws(()=>buildRoutingPool(hydrogenFixture(),{interactive:false,model}),(e:any)=>e.code==='model_policy_unavailable');
 }
});
test('an Antigravity-only ordinary automatic pool selects Hydrogen/Neon/Carbon, never Argon fallback',()=>{
 const snapshot=hydrogenFixture();
 const result=buildRoutingPool(snapshot,{interactive:false,engine:'antigravity'});
 assert(result.options.length>0);
 assert(result.options.every(row=>['gemini-4-hydrogen-medium','gemini-4-carbon-medium','gemini-4-neon-medium'].includes(row.value.model))&&result.options.some(row=>row.value.model==='gemini-4-carbon-medium'));
 assert(!result.options.some(row=>/argon/i.test(row.value.model)));
 snapshot.policy.candidates=snapshot.policy.candidates.filter(row=>!['gemini-4-hydrogen-medium','gemini-4-carbon-medium','gemini-4-neon-medium'].includes(row.model));
 assert.throws(()=>buildRoutingPool(snapshot,{interactive:false,engine:'antigravity'}),(e:any)=>e.code==='model_policy_unavailable');
 assert.throws(()=>buildRoutingPool(snapshot,{interactive:false,engine:'antigravity',model:'gemini-pro-orchestrator-argon'}),(e:any)=>e.code==='model_policy_unavailable');
});


test('Every Z.ai shape except the committed GLM 5.4 zcodex route stays out of the picker', () => {
 assert(hydrogenPolicy.candidates.filter((row:any)=>['zai','goz'].includes(row.engine)||['shared-zai','zcodex'].includes(row.account_id)).length===0);
 const glm54=hydrogenPolicy.candidates.find((row:any)=>row.account_id==='zai-central');
 assert.deepEqual([glm54.id,glm54.engine,glm54.model,glm54.effort],['glm-flash-zcodex','zcodex','glm-5.4','medium']);
 // hydrogenFixture still carries a zai-engine zai-central row with a huge weight, a healthy account and an advertised zai engine.
 const snapshot=hydrogenFixture();
 snapshot.machines.get('h1')!.capabilities!.push('effort:zai');
 for(const purpose of [undefined,'fix','implement','review','think'] as const)for(const interactive of [false,true])for(const tier of [undefined,'quick','daily','deep']){
  const result=buildRoutingPool(snapshot,{interactive,purpose,tier});
  assert(!result.options.some(row=>row.value.engine==='zai'||row.value.engine==='goz'||['shared-zai','zcodex'].includes(row.value.account_id)));
  // The committed zcodex candidate is only pooled where a host advertises the engine.
  assert(result.options.every(row=>row.value.engine!=='zcodex'));
 }
 for(const input of [{engine:'zai'},{model:'glm-5.3-flash'},{model:'zai-glm-flash'},{engine:'zai',model:'glm-5.3-flash',effort:'medium'}]){
  assert.throws(()=>buildRoutingPool(snapshot,{interactive:false,...input}),(e:any)=>e.code==='model_policy_unavailable',JSON.stringify(input));
 }
});

test('the GLM 5.4 zcodex route is selectable: ordinary, pinned engine and pinned model', () => {
 const snapshot=hydrogenFixture();
 snapshot.machines.set('h1',{connected:true,engines:['codex','claude','antigravity','go','zcodex'],
  capabilities:['headless','interactive','effort:codex','effort:claude','effort:antigravity','effort:zcodex']});
 // Ordinary default pool carries the medium-effort GLM 5.4 route next to the others.
 const ordinary=buildRoutingPool(snapshot,{interactive:false});
 const glm54=ordinary.options.filter(row=>row.value.engine==='zcodex');
 assert.equal(glm54.length,1);
 assert.deepEqual([glm54[0].value.policy_id,glm54[0].value.model,glm54[0].value.account_id],['glm-flash-zcodex','glm-5.4','zai-central']);
 // Explicit --engine zcodex pins the route even without other surviving candidates.
 const pinned=buildRoutingPool(snapshot,{interactive:false,engine:'zcodex'});
 assert.deepEqual(pinned.options.map(row=>row.value.model),['glm-5.4']);
 const byModel=buildRoutingPool(snapshot,{interactive:false,model:'glm-5.4'});
 assert.equal(byModel.options[0].value.policy_id,'glm-flash-zcodex');
 const byId=buildRoutingPool(snapshot,{interactive:false,model:'glm-flash-zcodex'});
 assert.equal(byId.options[0].value.model,'glm-5.4');
});

// ---- Codex reserve (AGENTS.md quota gate): fresh known quota strictly above 15%, fail closed ----
const reservePolicy=[
 ...pool.filter(row=>row.engine!=='zai'),
 {id:'zai-glm-flash',engine:'zai',model:'glm-5.3-flash',effort:'medium',account_id:'zai-central',weight:1,capabilities:[],enabled:true},
 {id:'codex-orin-route',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex-orin',weight:1,capabilities:[],enabled:true},
];
function reserveSnapshot(obs:Record<string,any>,policy:any[]=reservePolicy,machineEngines=['codex','claude','go','zai','antigravity']):RoutingSnapshot{
 const now=Date.now(),ids=[...new Set(policy.map(row=>row.account_id))];
 return {policy:{version:9,candidates:policy},observed_at:now,
  accounts:new Map(ids.map(id=>[id,{account:{enabled:true},credential_usable:true,hosts:['h1'],
   ...(typeof obs[id]==='number'?observed(obs[id],now):obs[id]??{})}])) as any,
  machines:new Map([['h1',{connected:true,engines:machineEngines,capabilities:['headless','interactive',...machineEngines.map(engine=>`effort:${engine}`)]}]])};
}
const codexIds=(result:ReturnType<typeof buildRoutingPool>)=>result.options.filter(row=>row.value.engine==='codex').map(row=>row.value.policy_id);
const allSeeds=[0,.1,.25,.5,.75,.9,.999999];

test('Codex reserve boundary: 6 and 15 are excluded, above 15 stays eligible, every purpose and tier',()=>{
 for(const purpose of [undefined,'fix','implement','review','think'] as any[]) for(const tier of [undefined,'light','deep','serious']){
  const input={interactive:false,purpose,tier};
  for(const left of [6,15,0,14.99]){
   const result=buildRoutingPool(reserveSnapshot({codex:left,'codex-orin':80,claude:80,'shared-go':80,'zai-central':80}),input as any);
   assert.ok(!codexIds(result).includes('codex-sol-medium')&&!codexIds(result).includes('codex-luna-max'),`${left} ${purpose} ${tier}`);
   assert.ok(result.diagnostics.excluded.some(row=>row.policy_id==='codex-sol-medium'&&row.account_id==='codex'&&row.reason==='codex_reserve'));
   assert.ok(codexIds(buildRoutingPool(reserveSnapshot({codex:left,'codex-orin':80,claude:80}),input as any)).includes('codex-orin-route'),'the other healthy Codex account remains eligible');
  }
  for(const left of [15.01,16,100]){
   const result=buildRoutingPool(reserveSnapshot({codex:left,'codex-orin':80,claude:80,'shared-go':80}),input as any);
   assert.ok(codexIds(result).includes('codex-sol-medium'),`${left} ${purpose} ${tier}`);
   assert.ok(!result.diagnostics.excluded.some(row=>row.reason==='codex_reserve'));
  }
 }
});

test('Codex reserve fails closed for missing, stale, invalid and unknown observations on every account',()=>{
 const now=Date.now(),good=observed(80,now);
 const bad:any[]=[undefined,{},{fresh:true},{fresh:true,quota:null},{...good,fresh:false},{quota:good.quota},
  {fresh:true,quota:{remaining:80,captured_at:now-31*60000,valid_until:now+60000}},
  {fresh:true,quota:{remaining:80,captured_at:now-60000,valid_until:now-1}},
  {fresh:true,quota:{remaining:80,captured_at:now+60000,valid_until:now+900000}},
  ...[-1,101,Number.NaN,Infinity,'80',true,null].map(remaining=>({fresh:true,quota:{remaining,captured_at:now,valid_until:now+900000}})),
  {fresh:true,quota:{remaining:80,captured_at:now,valid_until:now+3600001}}];
 for(const row of bad){
  const result=buildRoutingPool(reserveSnapshot({codex:row,'codex-orin':good,claude:80}),{interactive:false});
  assert.deepEqual(codexIds(result),['codex-orin-route'],JSON.stringify(row));
  assert.ok(result.options.some(opt=>opt.value.engine==='claude'));
  // The second account fails closed independently of the first.
  const second=buildRoutingPool(reserveSnapshot({codex:good,'codex-orin':row,claude:80}),{interactive:false});
  assert.ok(codexIds(second).every(id=>id!=='codex-orin-route'),JSON.stringify(row));
  assert.ok(codexIds(second).includes('codex-sol-medium'));
 }
});

test('Codex reserve is not restorable by explicit model/engine, override, effort or an exhausted pool',()=>{
 const low=reserveSnapshot({codex:6,'codex-orin':null,claude:80,'shared-go':80,'zai-central':80,gemini:80} as any);
 for(const input of [{model:'gpt-6.1-sol'},{engine:'codex'},{model:'gpt-6-luna',engine:'codex'},{engine:'codex',effort:'medium'},
  {model:'gpt-6.1-sol',override_reason:'explicit please',machine_id:'h1'},{engine:'codex',tier:'deep',interactive:true}]){
  assert.throws(()=>buildRoutingPool(low,{interactive:false,...input} as any),(e:any)=>e.code==='model_policy_unavailable'&&e.status===503,JSON.stringify(input));
 }
 const onlyCodex=reserveSnapshot({codex:10,'codex-orin':10},reservePolicy.filter(row=>row.engine==='codex'));
 for(const input of [{},{tier:'deep'},{with_goal:true},{machine_id:'h1'},{workspace:'agent-hub'}])
  assert.throws(()=>buildRoutingPool(onlyCodex,{interactive:true,...input} as any),(e:any)=>e.code==='model_policy_unavailable'&&e.status===503,JSON.stringify(input));
 // One fresh >15 account in an otherwise exhausted pool is the only survivor, even when explicit.
 const mixedAccounts=reserveSnapshot({codex:10,'codex-orin':20},reservePolicy.filter(row=>row.engine==='codex'));
 assert.deepEqual(codexIds(buildRoutingPool(mixedAccounts,{interactive:true,engine:'codex'})),['codex-orin-route']);
});

test('Codex reserve leaves other providers on advisory 5% and unknown semantics, and ZAI is never picked',()=>{
 const snap=reserveSnapshot({codex:6,'codex-orin':6,claude:7,'shared-go':5,'zai-central':null,gemini:6} as any);
 const result=buildRoutingPool(snap,{interactive:false});
 const engines=new Set(result.options.map(row=>row.value.engine));
 assert.ok(!engines.has('codex'));
 for(const engine of ['claude','go'])assert.ok(engines.has(engine),engine);
 const below=buildRoutingPool(reserveSnapshot({codex:100,claude:4.99,'shared-go':4.99,'zai-central':null,'codex-orin':100,gemini:6} as any),{interactive:false});
 assert.ok(below.diagnostics.excluded.some(row=>row.policy_id==='go-muse'&&row.reason==='quota_below_minimum'));
 // No zai-central in the Hub picker: a stored zai-central row stays unselectable even with healthy quota and an explicit request.
 assert.ok(!engines.has('zai'));
 assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:6,'codex-orin':6,claude:80,'zai-central':80}),{interactive:false,model:'glm-5.3-flash'}),(e:any)=>e.code==='model_policy_unavailable');
 assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:6,claude:80,'zai-central':80}),{interactive:false,engine:'zai',tier:'deep'}),(e:any)=>e.code==='model_policy_unavailable');
 // Every provider below 5% still follows the existing advisory fallback, never a refusal.
 const exhaustedOthers=buildRoutingPool(reserveSnapshot({codex:100,'codex-orin':100,claude:1,'shared-go':1,'zai-central':1,gemini:1}),{interactive:false});
 assert.ok(exhaustedOthers.options.length>0);
});

test('Codex reserve keeps weights and multiplicity while Luna stays explicit-only',()=>{
 const snap=reserveSnapshot({codex:6,'codex-orin':60,claude:60,'shared-go':60,'zai-central':60,gemini:60});
 const result=buildRoutingPool(snap,{interactive:false});
 assert.ok(Math.abs(result.diagnostics.pool.reduce((sum,row)=>sum+row.share,0)-1)<1e-12);
 assert.ok(result.diagnostics.pool.every(row=>row.share>=.03));
 assert.ok(!result.diagnostics.pool.some(row=>row.policy_id==='codex-sol-medium'||row.policy_id==='codex-luna-max'));
 assert.equal(result.diagnostics.share_floor?.applied,true);
 const withLuna=buildRoutingPool(reserveSnapshot({codex:90,'codex-orin':60,claude:60,'shared-go':60,'zai-central':60,gemini:60}),{interactive:false});
 assert.ok(!withLuna.diagnostics.pool.some(row=>row.policy_id==='codex-luna-max'));
 const explicitLuna=buildRoutingPool(reserveSnapshot({codex:90,'codex-orin':60,claude:60,'shared-go':60,'zai-central':60,gemini:60}),{interactive:false,model:'codex-luna-max'});
 assert.deepEqual(explicitLuna.options.map(row=>row.value.policy_id),['codex-luna-max']);
});

test('Codex reserve: seeded draws never select an excluded Codex candidate, including through the actual picker',async()=>{
 const snap=reserveSnapshot({codex:6,'codex-orin':15,claude:80,'shared-go':80,'zai-central':80,gemini:80});
 const result=buildRoutingPool(snap,{interactive:false});
 let excludedCodex=0;
 for(let i=0;i<500;i++){
  const chosen=weightedChoice(result.options,()=>(i+.5)/500);
  if(chosen.engine==='codex')excludedCodex++;
 }
 assert.equal(excludedCodex,0);
 for(const draw of allSeeds)assert.notEqual(weightedChoice(result.options,()=>draw).engine,'codex');
 // Live-shaped: first Codex account fresh 6%, second account stale/unknown.
 const env=poolEnv({codex:true,claude:true,'shared-go':true,'zai-central':true,gemini:true},{codex:6,claude:80,'shared-go':60,'zai-central':60,gemini:60});
 for(const draw of allSeeds){
  const route=await pickModelRoute(env,{interactive:false},()=>draw);
  assert.notEqual(route.engine,'codex');
 }
});


// ---- Confirmed exhausted quota (intake 8146b538): a fresh valid observation at or below ----
// ---- the account floor is a hard exclusion; stale/unknown never is; no reserve above it ----
const exhaustedRefusal=(e:any)=>e.code==='model_quota_exhausted'&&e.status===503;
const claudeOnly=reservePolicy.filter(row=>row.id==='claude-opus-medium');
const healthyOthers={codex:80,'codex-orin':80,'shared-go':80,'zai-central':80,gemini:80};

test('confirmed exhausted quota: an ordinary pick falls back to the healthy routes and names the shared account',async()=>{
 const snap=reserveSnapshot({...healthyOthers,claude:0});
 const result=buildRoutingPool(snap,{interactive:false});
 assert.ok(!result.options.some(row=>row.value.engine==='claude'));
 // One account serves several policies: every eligible policy on it goes at once.
 const claudePolicies=eligibleCandidates(snap.policy,{interactive:false}).filter(row=>row.account_id==='claude').map(row=>row.id);
 assert.deepEqual(result.diagnostics.excluded.filter(row=>row.account_id==='claude'),
  claudePolicies.map(id=>({policy_id:id,account_id:'claude',reason:'quota_exhausted'})));
 assert.ok(!result.diagnostics.advisories?.some(row=>row.account_id==='claude'),'a hard exclusion is never restored as an advisory');
 assert.deepEqual(result.diagnostics.warnings,[]);
 assert.ok(Math.abs(result.diagnostics.pool.reduce((sum,row)=>sum+row.share,0)-1)<1e-12);
 for(const draw of allSeeds)assert.notEqual(weightedChoice(result.options,()=>draw).engine,'claude');
 // Live shape: v28 never again offers the 09:59 CET weight-0.01 share-100% singleton.
 const env=poolEnv({codex:true,claude:true,'shared-go':true},{codex:80,claude:0,'shared-go':80});
 for(const draw of allSeeds){
  const picked=await pickModelRouteDetailed(env,{interactive:false},()=>draw);
  assert.notEqual(picked.route.engine,'claude');
  assert.ok(picked.diagnostics.excluded.some(row=>row.account_id==='claude'&&row.reason==='quota_exhausted'));
 }
});

test('confirmed exhausted quota: a pinned or singleton route is refused with an observable reason, never restored',async()=>{
 const zero=reserveSnapshot({...healthyOthers,claude:0});
 for(const input of [{model:'opus'},{model:'sonnet'},{engine:'claude'},{model:'opus',effort:'medium'},
  {model:'opus',override_reason:'explicit please'},{model:'opus',machine_id:'h1'},{model:'opus',tier:'deep'},
  {model:'opus',interactive:true},{model:'opus',interactive:true,with_goal:true},{engine:'claude',tier:'deep',interactive:true}]){
  assert.throws(()=>buildRoutingPool(zero,{interactive:false,...input} as any),exhaustedRefusal,JSON.stringify(input));
 }
 // The refusal names the account and its policies.
 assert.throws(()=>buildRoutingPool(zero,{interactive:false,model:'opus'}),(e:any)=>{
  assert.equal(e.code,'model_quota_exhausted');
  assert.deepEqual(JSON.parse(e.detail),{reason:'quota_exhausted',
   excluded:[{policy_id:'claude-opus-medium',account_id:'claude',reason:'quota_exhausted'}]});
  return true;
 });
 // A single-candidate degraded pool is a refusal, not a 100% pick of an exhausted account.
 assert.throws(()=>buildRoutingPool(reserveSnapshot({claude:0},claudeOnly),{interactive:false}),exhaustedRefusal);
 assert.throws(()=>buildRoutingPool(reserveSnapshot({claude:0},claudeOnly),{interactive:false,model:'opus'}),exhaustedRefusal);
 // One healthy route beside it survives, and an explicit request for the exhausted engine is still refused.
 const beside=reservePolicy.filter(row=>['claude-opus-medium','go-muse'].includes(row.id));
 assert.deepEqual(buildRoutingPool(reserveSnapshot({claude:0,'shared-go':80},beside),{interactive:false}).options.map(row=>row.value.policy_id),['go-muse']);
 assert.throws(()=>buildRoutingPool(reserveSnapshot({claude:0,'shared-go':80},beside),{interactive:false,engine:'claude'}),exhaustedRefusal);
 // A repeat that narrows to the exhausted account (a continuation re-sends engine+model) is refused too.
 assert.throws(()=>buildRoutingPool(reserveSnapshot({claude:0},[...claudeOnly,{...claudeOnly[0],id:'claude-opus-high',effort:'high'}]),
  {interactive:false,engine:'claude',model:'opus',effort:'medium'}),exhaustedRefusal);
 // Codex and go-orin keep their own reserve reasons and code; a mixed empty pool stays the generic refusal.
 const codexOnly=reservePolicy.filter(row=>row.engine==='codex');
 assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:0,'codex-orin':null},codexOnly),{interactive:false}),
  (e:any)=>e.code==='model_policy_unavailable'&&e.status===503);
 assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:0,'codex-orin':null,claude:0},[...codexOnly,...claudeOnly]),{interactive:false}),
  (e:any)=>e.code==='model_policy_unavailable'&&e.status===503);
 // Through the actual picker, the operator's pin gets the typed refusal instead of a 429 at the provider.
 const env=poolEnv({claude:true,'shared-go':true},{claude:0,'shared-go':80},['claude','go'],
  pool.filter(row=>['claude-sonnet-medium','claude-opus-medium','go-muse'].includes(row.id)));
 await assert.rejects(()=>pickModelRouteDetailed(env,{interactive:false,model:'opus'}),exhaustedRefusal);
 await assert.rejects(()=>pickModelRouteDetailed(env,{interactive:false,engine:'claude'}),exhaustedRefusal);
 assert.equal((await pickModelRouteDetailed(env,{interactive:false},()=>0)).route.policy_id,'go-muse');
});

test('confirmed exhausted quota: stale, unknown or invalidated zero is never exhaustion, and positive headroom gets no new reserve',()=>{
 const now=Date.now();
 const notConfirmed:any[]=[undefined,{}, {fresh:true},{fresh:true,quota:null},
  {...observed(0,now),fresh:false},
  {fresh:true,quota:{remaining:0,captured_at:now-31*60000,valid_until:now+60000}},
  {fresh:true,quota:{remaining:0,captured_at:now-60000,valid_until:now-1}},
  {fresh:true,quota:{remaining:0,captured_at:now+60000,valid_until:now+900000}},
  {fresh:true,quota:{remaining:0,captured_at:now,valid_until:now+3600001}}];
 for(const row of notConfirmed){
  const result=buildRoutingPool(reserveSnapshot({...healthyOthers,claude:row}),{interactive:false});
  const claude=result.options.find(opt=>opt.value.engine==='claude');
  assert.ok(claude,JSON.stringify(row));
  assert.equal(claude.value.quota_remaining,null,'unknown is not a measured zero');
  assert.ok(!result.diagnostics.excluded.some(entry=>entry.reason==='quota_exhausted'),JSON.stringify(row));
  assert.ok(result.diagnostics.warnings?.some(entry=>entry.account_id==='claude'&&entry.reason==='quota_stale'),JSON.stringify(row));
  // An explicit route on unknown quota stays available: it is not refused as exhausted.
  assert.deepEqual(buildRoutingPool(reserveSnapshot({claude:row},claudeOnly),{interactive:false,model:'opus'}).options.map(opt=>opt.value.policy_id),
   ['claude-opus-medium'],JSON.stringify(row));
 }
 for(const left of [0.01,0.5,4.99]){
  const result=buildRoutingPool(reserveSnapshot({...healthyOthers,claude:left}),{interactive:false});
  assert.ok(result.diagnostics.excluded.some(row=>row.account_id==='claude'&&row.reason==='quota_below_minimum'),String(left));
  assert.ok(!result.diagnostics.excluded.some(row=>row.reason==='quota_exhausted'),String(left));
  // Positive headroom keeps the advisory rule: a pin still gets its route.
  assert.deepEqual(buildRoutingPool(reserveSnapshot({claude:left},claudeOnly),{interactive:false,model:'opus'}).options.map(opt=>opt.value.policy_id),
   ['claude-opus-medium'],String(left));
 }
});

test('confirmed exhausted quota: window semantics (reset_at never lifts it) and the account floor decide',()=>{
 const now=Date.now();
 // reset_at is the earliest window reset (the 5-hour one), not the binding weekly window's.
 const pastReset={fresh:true,quota:{remaining:0,captured_at:now-1000,valid_until:now+299000,reset_at:now-500}};
 const result=buildRoutingPool(reserveSnapshot({...healthyOthers,claude:pastReset}),{interactive:false});
 assert.ok(!result.options.some(row=>row.value.engine==='claude'));
 assert.ok(result.diagnostics.excluded.some(row=>row.account_id==='claude'&&row.reason==='quota_exhausted'));
 // Only observation freshness ends it: the same zero one second past its validity is unknown again.
 const expired={fresh:false,quota:{remaining:0,captured_at:now-301000,valid_until:now-1000,reset_at:now-500}};
 assert.ok(buildRoutingPool(reserveSnapshot({...healthyOthers,claude:expired}),{interactive:false}).options.some(row=>row.value.engine==='claude'));
 // account.min_remaining is the floor the quota projection and managed admission already use.
 const floor=(remaining:number)=>({...observed(remaining,now),account:{enabled:true,min_remaining:3}});
 const atFloor=buildRoutingPool(reserveSnapshot({codex:80,'shared-go':80,gemini:80,claude:floor(3)}),{interactive:false});
 assert.ok(atFloor.diagnostics.excluded.some(row=>row.account_id==='claude'&&row.reason==='quota_exhausted'));
 const aboveFloor=buildRoutingPool(reserveSnapshot({codex:80,'shared-go':80,gemini:80,claude:floor(3.01)}),{interactive:false});
 assert.ok(!aboveFloor.diagnostics.excluded.some(row=>row.reason==='quota_exhausted'));
});

test('quota classification: confirmed exhaustion with healthy alternatives stays a routine observation naming the account',async()=>{
 const result=await quotaClassificationPick({codex:80,claude:0,muse:80});
 assert.notEqual(result.route.engine,'claude');
 // Sol, Hydrogen and Muse stay: a wide healthy pool, so the routine exclusion is not a degradation.
 assert.equal(result.diagnostics.pool_degraded,false);
 assert.ok(result.diagnostics.excluded.some(row=>row.account_id==='claude'&&row.reason==='quota_exhausted'));
 assert.deepEqual(result.decisions,{picker_excluded:['observation'],picker_quota_stale:['observation']});
 assert.equal(result.logs.length,1);assert.equal(result.logs[0].level,'info');
 assert.ok(!result.logs[0].args[0].includes('alert='));
 assert.deepEqual(JSON.parse(result.logs[0].args[1]),result.diagnostics.excluded);
});


// These exercise production routing decisions and their observer/log seam, not
// evidence enrollment, SMTP delivery, or a fabricated healthy coverage baseline.
async function quotaClassificationPick(options: {codex?: number; muse?: number; claude?: number; expiredMuse?: boolean; staleCodex?: boolean; policy?: any[]} = {}) {
 const policy = options.policy ?? JSON.parse(readFileSync(new URL('../../config/model-policy.json', import.meta.url),'utf8')).candidates
   .filter((row:any)=>['codex-luna-max','codex-sol-medium','claude-sonnet-medium','claude-opus-medium','antigravity-hydrogen-medium','go-muse'].includes(row.id));
 const env = poolEnv({codex:true,claude:true,gemini:true,'shared-go':!options.expiredMuse},
   {claude:options.claude??80,gemini:80,...(options.staleCodex?{}:{codex:options.codex??6}),'shared-go':options.muse??4},
   ['codex','claude','antigravity','go'],policy);
 const decisions:Record<string,string[]>={picker_excluded:[],picker_quota_stale:[]};
 env.PICKER_DIAGNOSTIC_EVIDENCE=Object.fromEntries(Object.keys(decisions).map(producer=>[producer,{
   begin:()=>producer, invalidate:()=>assert.fail('unexpected observer invalidation'),
   finish:async(identity:unknown,decision:string)=>{assert.equal(identity,producer);decisions[producer].push(decision);},
 }]));
 const logs:{level:string;args:any[]}[]=[];
 const error=console.error,info=console.info;
 console.error=(...args:any[])=>{logs.push({level:'error',args});};
 console.info=(...args:any[])=>{logs.push({level:'info',args});};
 try { return {...await pickModelRouteDetailed(env,{interactive:true},()=>0.5),decisions,logs}; }
 finally {console.error=error;console.info=info;}
}

test('quota classification: healthy three-model pool keeps routine exclusions without alert decisions',async()=>{
 for(const codex of [6,15]) {
  const result=await quotaClassificationPick({codex});
  assert.equal(result.diagnostics.pool_degraded,false);
  assert.deepEqual(new Set(result.diagnostics.pool.map(row=>row.model)),new Set(['sonnet','opus','gemini-4-hydrogen-medium']));
  assert.deepEqual(new Set(result.diagnostics.excluded.map(row=>row.reason)),new Set(['codex_reserve','quota_below_minimum']));
  assert.deepEqual(result.decisions,{picker_excluded:['observation'],picker_quota_stale:['observation']});
  assert.equal(result.logs.length,1);assert.equal(result.logs[0].level,'info');
  assert.ok(result.logs[0].args[0].includes('observation'));assert.ok(!result.logs[0].args[0].includes('alert='));
  assert.deepEqual(JSON.parse(result.logs[0].args[1]),result.diagnostics.excluded,'all excluded rows remain visible');
  assert.notEqual(result.route.engine,'codex');
 }
});

test('quota classification: mixed real credential exclusions remain alerting with routine rows intact',async()=>{
 const result=await quotaClassificationPick({expiredMuse:true});
 assert.equal(result.diagnostics.pool_degraded,false);
 assert.ok(result.diagnostics.excluded.some(row=>row.reason==='codex_reserve'));
 assert.ok(result.diagnostics.excluded.some(row=>row.reason==='credential_expired'));
 assert.deepEqual(result.decisions.picker_excluded,['alert']);
 const log=result.logs.find(row=>String(row.args[0]).includes('MODEL_PICKER_EXCLUDED'))!;
 assert.equal(log.level,'error');assert.ok(log.args[0].includes('alert=dev@dtcdev.click'));
 assert.deepEqual(JSON.parse(log.args[1]),result.diagnostics.excluded);
});

test('quota classification: missing quota still alerts stale and excludes Codex without revival',async()=>{
 const result=await quotaClassificationPick({staleCodex:true});
 assert.ok(result.diagnostics.warnings?.some(row=>row.account_id==='codex'&&row.reason==='quota_stale'));
 assert.deepEqual(result.decisions,{picker_excluded:['observation'],picker_quota_stale:['alert']});
 assert.ok(result.logs.some(row=>row.level==='error'&&String(row.args[0]).includes('QUOTA_STALE alert=dev@')));
 assert.notEqual(result.route.engine,'codex');assert.equal(result.diagnostics.pool_degraded,false);
});

test('quota classification: only the three exact routine reasons are non-alerting, including mixed future reasons',async()=>{
 const {pickerExclusionsNeedAlert}=await import('../src/model-picker.ts');
 const row=(reason:string)=>({policy_id:'synthetic-boundary',account_id:'synthetic',reason});
 assert.equal(pickerExclusionsNeedAlert([]),false);
 for(const reason of ['codex_reserve','quota_below_minimum','quota_exhausted']) assert.equal(pickerExclusionsNeedAlert([row(reason)]),false);
 for(const reason of ['credential_expired','local_credentials_missing','central_credentials_unavailable','engine_not_advertised',
  'goal_not_advertised','future_reason','','CODEX_RESERVE','quota_below_minimum ','assistant_reserve','quota_exhausted ']) {
  assert.equal(pickerExclusionsNeedAlert([row(reason)]),true,reason);
  assert.equal(pickerExclusionsNeedAlert([row('codex_reserve'),row(reason),row('quota_below_minimum')]),true,reason);
 }
});

test('quota classification: degraded pool remains degraded after normal reserve filtering',async()=>{
 const policy=JSON.parse(readFileSync(new URL('../../config/model-policy.json', import.meta.url),'utf8')).candidates
   .filter((row:any)=>['codex-sol-medium','claude-sonnet-medium'].includes(row.id));
 const result=await quotaClassificationPick({policy});
 assert.equal(result.diagnostics.pool_degraded,true);assert.equal(result.route.model,'sonnet');
 assert.deepEqual(result.decisions.picker_excluded,['observation']);
});


function firstFaultPair(env:any, fail?:'begin'|'sync_finish'|'async_finish') {
 const records=Object.fromEntries(['picker_excluded','picker_quota_stale'].map(role=>[role,{reasons:[] as unknown[],finished:0}]));
 env.PICKER_DIAGNOSTIC_EVIDENCE=Object.fromEntries(Object.entries(records).map(([role,row])=>[role,{
  begin(){if(fail==='begin')throw new Error('TOKEN=synthetic-begin');return 1;},
  finish(){row.finished++;if(fail==='sync_finish')throw new Error('TOKEN=synthetic-finish');
   return fail==='async_finish'?Promise.reject(new Error('TOKEN=synthetic-finish')):Promise.resolve();},
  invalidate(reason:unknown){row.reasons.push(reason);},snapshot:async()=>({})
 }]));
 return records;
}
function firstFaultControl(env:any, replacement:(path:string)=>Response|undefined) {
 const previous=env.CONTROL;
 env.CONTROL={idFromName:(id:string)=>id,get:(id:string)=>({fetch:async(url:string,init?:any)=>
  replacement(new URL(url).pathname)??previous.get(id).fetch(url,init)})};
}

test('first fault picker snapshot and pool failures retain original business error and safe stage',async()=>{
 const cases=[
  ['snapshot','picker_snapshot_failed'],['data','picker_snapshot_data_unavailable'],
  ['snapshot_host','picker_snapshot_no_host'],['policy','picker_snapshot_policy_unavailable'],
  ['pool_host','picker_pool_no_host'],['pool_policy','picker_pool_policy_unavailable']
 ] as const;
 for(const [kind,expected] of cases){
  const {env}=envFor({codex:80,claude:80});const records=firstFaultPair(env);
  const injected=new Error('TOKEN=synthetic provider path /private/not-for-wire');
  if(kind==='snapshot')env.CONTROL={idFromName:(x:string)=>x,get:()=>({fetch:async()=>{throw injected;}})};
  if(kind==='data')firstFaultControl(env,path=>path==='/_routing-policy'?Response.json({}, {status:503}):undefined);
  if(kind==='policy')firstFaultControl(env,path=>path==='/_routing-policy'?Response.json({version:1,candidates:[]}):undefined);
  if(kind==='snapshot_host'){
   firstFaultControl(env,path=>path==='/api/directory'?Response.json({items:[],next:null}):undefined);
   env.ACCOUNTS={idFromName:(x:string)=>x,get:()=>({fetch:async()=>Response.json({hosts:[]})})};
  }
  if(kind==='pool_host')env.MACHINES={idFromName:(x:string)=>x,get:()=>({fetch:async()=>Response.json({machine_id:'h1',connected:false,engines:[]})})};
  if(kind==='pool_policy'){
   firstFaultControl(env,path=>path==='/_routing-policy'?Response.json({version:1,candidates:[candidates[0]]}):undefined);
   env.ACCOUNTS={idFromName:(x:string)=>x,get:()=>({fetch:async()=>Response.json({hosts:['h1'],quota:{remaining:0,captured_at:Date.now(),valid_until:Date.now()+900000}})})};
  }
  await assert.rejects(pickModelRouteDetailed(env,{interactive:true},()=>0),error=>kind==='snapshot'?error===injected:true);
  for(const row of Object.values(records)){assert.deepEqual(row.reasons,[expected]);assert.equal(row.finished,0);}
  assert.ok(!JSON.stringify(records).includes('TOKEN='));
 }
});
test('first fault picker begin and sync or async finish errors never change successful choice',async()=>{
 for(const fail of ['begin','sync_finish','async_finish'] as const){
  const {env}=envFor({codex:80,claude:80});const records=firstFaultPair(env,fail);
  const result=await pickModelRouteDetailed(env,{interactive:true},()=>0);
  assert.equal(result.route.engine,'codex');
  await new Promise<void>(done=>setImmediate(done));
  for(const row of Object.values(records))assert.deepEqual(row.reasons,[fail==='begin'?'picker_begin_failed':'picker_finish_failed']);
 }
});
test('first fault completed decisions stay settled when weighted choice itself throws',async()=>{
 const {env}=envFor({codex:80,claude:80});const records=firstFaultPair(env);
 const original=new Error('TOKEN=synthetic-choice');
 await assert.rejects(pickModelRouteDetailed(env,{interactive:true},()=>{throw original;}),error=>error===original);
 for(const row of Object.values(records)){assert.equal(row.finished,1);assert.deepEqual(row.reasons,[]);}
});

test('first fault unknown public code or throwing code getter keeps stage fallback and original error',async()=>{
 const {HttpError}=await import('../src/http.ts');
 for(const throwingGetter of [false,true]){
  const {env}=envFor({codex:80,claude:80});const records=firstFaultPair(env);
  const original=new HttpError('TOKEN=synthetic-unknown-code',503,'/private/provider/detail');
  if(throwingGetter)Object.defineProperty(original,'code',{get(){throw new Error('private getter failure');}});
  env.CONTROL={idFromName:(id:string)=>id,get:()=>({fetch:async()=>{throw original;}})};
  await assert.rejects(pickModelRouteDetailed(env,{interactive:true},()=>0),error=>error===original);
  for(const row of Object.values(records))assert.deepEqual(row.reasons,['picker_snapshot_failed']);
 }
});


// ---- intake 10a76faa: --effort high and --tier deep route to a strong model at high effort ----
test('--effort high routes to Opus at high effort instead of model_policy_unavailable',()=>{
 for(const interactive of [false,true])for(const tier of [undefined,'deep']){
  const result=buildRoutingPool(hydrogenFixture(),{interactive,effort:'high',tier});
  assert(result.options.length>0);
  for(const draw of [0,.25,.5,.75,.999999]){
   const picked=weightedChoice(result.options,()=>draw);
   assert.deepEqual([picked.policy_id,picked.engine,picked.model,picked.effort],['claude-opus-high','claude','opus','high']);
  }
 }
});
test('--tier deep without effort picks a strong high-effort route, never Hydrogen',()=>{
 for(const tier of ['deep','complex','serious','DEEP'])for(const interactive of [false,true]){
  const result=buildRoutingPool(hydrogenFixture(),{interactive,tier});
  assert.deepEqual([...new Set(result.options.map(row=>row.value.policy_id))],['claude-opus-high']);
  assert(result.diagnostics.excluded.some(row=>row.policy_id==='antigravity-hydrogen-medium'&&row.reason==='deep_prefers_strong_model'));
 }
});
test('deep tier falls back to strong medium routes when the high-effort account is unusable, and never refuses',()=>{
 const snapshot=hydrogenFixture();
 for(const id of ['claude'])snapshot.accounts.set(id,{...snapshot.accounts.get(id)!,quota:{remaining:1,captured_at:snapshot.observed_at,valid_until:snapshot.observed_at+900000}});
 const result=buildRoutingPool(snapshot,{interactive:false,tier:'deep'});
 const models=new Set(result.options.map(row=>row.value.model));
 assert.deepEqual([...models].sort(),['gemini-4-carbon-medium','gpt-6.2-sol']);
 assert(result.diagnostics.advisories!.some(row=>row.reason==='deep_prefers_high_effort'));
});
test('high effort never joins ordinary picks or plain --model opus, and stays opt-in by effort, policy id or deep tier',()=>{
 for(const input of [{},{tier:'daily'},{tier:'quick'},{purpose:'review' as const},{purpose:'implement' as const},{model:'opus'},{engine:'claude'}]){
  const result=buildRoutingPool(hydrogenFixture(),{interactive:false,...input});
  assert(!result.options.some(row=>row.value.effort==='high'),JSON.stringify(input));
 }
 assert.deepEqual([...new Set(buildRoutingPool(hydrogenFixture(),{interactive:false,model:'claude-opus-high'}).options.map(row=>row.value.policy_id))],['claude-opus-high']);
 // Astra stays review/think-only and explicit; Sol/Carbon stay at bounded effort, so no high route exists for them.
 assert.throws(()=>buildRoutingPool(hydrogenFixture(),{interactive:false,effort:'high',model:'gpt-6-astra'}),/astra_not_for_implementation/);
 for(const model of ['gpt-6.1-sol','gemini-4-carbon-medium'])
  assert.throws(()=>buildRoutingPool(hydrogenFixture(),{interactive:false,effort:'high',model}),(e:any)=>e.code==='model_policy_unavailable');
});

// Explicit model intent, not placement/purpose/effort hints, authorizes Luna.
test('Luna never joins model-less pools across purposes tiers engines and effort hints',()=>{
 const policy=[...reservePolicy,{id:'claude-opus-high',engine:'claude',model:'opus',effort:'high',account_id:'claude',weight:1,capabilities:[],enabled:true}];
 for(const purpose of [undefined,'implement','fix','review','think'] as any[])
  for(const tier of [undefined,'quick','daily','deep'])for(const effort of [undefined,'medium','max'])
   for(const engine of [undefined,'codex'])for(const interactive of [false,true]){
    const snapshot=reserveSnapshot({codex:90,'codex-orin':90,claude:90,'shared-go':90,'zai-central':90,gemini:90},policy);
    const input={interactive,purpose,tier,effort,engine};
    try{
     const result=buildRoutingPool(snapshot,input as any);
     assert.ok(result.options.every(row=>!/luna/i.test(row.value.model+' '+row.value.policy_id)),JSON.stringify(input));
     assert.ok(result.diagnostics.pool.every(row=>!/luna/i.test(row.model+' '+row.policy_id)),JSON.stringify(input));
    }catch(error){assert.equal((error as any).code,'model_policy_unavailable',JSON.stringify(input));}
   }
});
test('explicit Luna canonical alias and exact policy remain usable without a new reason gate',async()=>{
 for(const model of ['gpt-6-luna','luna','codex-luna-max']){
  const snapshot=reserveSnapshot({codex:90,'codex-orin':90,claude:90,'shared-go':90,'zai-central':90});
  for(const purpose of ['implement','fix','review','think'] as Array<'implement'|'fix'|'review'|'think'>){
   const result=buildRoutingPool(snapshot,{interactive:false,model,purpose});
   assert.deepEqual(result.options.map(row=>row.value.policy_id),['codex-luna-max']);
   assert.equal(result.options[0].value.model,'gpt-6-luna');assert.equal(result.options[0].value.effort,'max');
  }
 }
 const opaque=reservePolicy.map(row=>row.id==='codex-luna-max'?{...row,id:'work-route-17'}:row);
 assert.deepEqual(buildRoutingPool(reserveSnapshot({codex:90},opaque),{interactive:false,model:'work-route-17'}).options.map(row=>row.value.policy_id),['work-route-17']);
 const {env}=envFor({codex:90},true);
 const route=await pickModelRoute(env,{interactive:false,model:'luna'},()=>0);
 assert.equal(route.model,'gpt-6-luna');assert.equal(route.override_reason,'explicit_route');
});
test('explicit Luna still refuses disabled quota-stale unknown reserve and disconnected hosts',()=>{
 for(const model of ['gpt-6-luna','luna','codex-luna-max']){
  for(const left of [0,6,15,null])assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:left as any}),{interactive:false,model}),
   (error:any)=>error.code==='model_policy_unavailable');
  const stale=reserveSnapshot({codex:90});stale.accounts.get('codex')!.quota!.valid_until=stale.observed_at;
  assert.throws(()=>buildRoutingPool(stale,{interactive:false,model}),(error:any)=>error.code==='model_policy_unavailable');
  const disabled=reserveSnapshot({codex:90},reservePolicy.map(row=>({...row,enabled:row.id!=='codex-luna-max'})));
  assert.throws(()=>buildRoutingPool(disabled,{interactive:false,model}),(error:any)=>error.code==='model_policy_unavailable');
  const host=reserveSnapshot({codex:90});host.machines.get('h1')!.connected=false;
  assert.throws(()=>buildRoutingPool(host,{interactive:false,model}),(error:any)=>error.code==='no_connected_host');
 }
});
test('non-Luna and Fable model aliases never authorize a hidden Luna policy',()=>{
 const luna=reservePolicy.find(row=>row.id==='codex-luna-max')!;
 const catalog=JSON.parse(readFileSync(new URL('../../config/model-routing.json',import.meta.url),'utf8'));
 const names=new Set<string>(['fable','claude-fable-5-2',...catalog.models.filter((row:any)=>!/luna/i.test(row.id+' '+row.model)).flatMap((row:any)=>[row.id,row.model])]);
 for(const model of names){
  const policy=[{...luna,id:model}];
  assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:90},policy),{interactive:false,model,purpose:'think'}),
   (error:any)=>error.code==='model_policy_unavailable',model);
 }
 const collision=[{...luna,id:'gpt-6.1-sol'},...reservePolicy.filter(row=>row.id==='codex-sol-medium')];
 const result=buildRoutingPool(reserveSnapshot({codex:90},collision),{interactive:false,model:'gpt-6.1-sol'});
 assert.deepEqual(result.options.map(row=>row.value.policy_id),['codex-sol-medium']);
});
test('explicit Luna selector collisions never authorize an unrelated model or default fallback',()=>{
 const luna=reservePolicy.find(row=>row.id==='codex-luna-max')!;
 const nonLuna={...reservePolicy.find(row=>row.id==='codex-sol-medium')!,id:'luna'};
 for(const model of ['luna','gpt-6-luna']){
  const colliding={...nonLuna,id:model};
  assert.throws(()=>buildRoutingPool(reserveSnapshot({codex:90},[luna,colliding]),{interactive:false,model}),
   (error:any)=>error.code==='model_policy_unavailable');
 }
 const only=reserveSnapshot({codex:90},[luna]);
 assert.throws(()=>buildRoutingPool(only,{interactive:false}),(error:any)=>error.code==='model_policy_unavailable');
 assert.throws(()=>buildRoutingPool(only,{interactive:false,engine:'codex',effort:'max',tier:'deep'}),
  (error:any)=>error.code==='model_policy_unavailable');
});

test('valid non-Luna models retain custom Luna-text policy IDs for default and explicit picks',()=>{
 const policy=[{...reservePolicy.find(row=>row.id==='codex-sol-medium')!,id:'luna-compat'}];
 for(const model of [undefined,'gpt-6.1-sol','luna-compat']){
  const result=buildRoutingPool(reserveSnapshot({codex:90},policy),{interactive:false,model});
  assert.deepEqual(result.options.map(row=>row.value.model),['gpt-6.1-sol']);
  assert.deepEqual(result.options.map(row=>row.value.policy_id),['luna-compat']);
 }
});


test('actual mixed Python heartbeat preserves interactive Codex and excludes its unready headless mode',async()=>{
 const {spawnSync}=await import('node:child_process'),{fileURLToPath}=await import('node:url');
 const {mkdtempSync,mkdirSync,rmSync}=await import('node:fs'),{join}=await import('node:path');
 const temp=fileURLToPath(new URL('../../.local/tmp/',import.meta.url));mkdirSync(temp,{recursive:true});
 const home=mkdtempSync(join(temp,'codex-mode-heartbeat-'));
 try{
  const script=`import sys,os,json,types
os.environ.clear();os.environ.update(HOME=sys.argv[2],PATH='/usr/bin:/bin')
sys.path.insert(0,sys.argv[1])
from unittest.mock import patch
from agent_hub_host.agent import Bridge
from agent_hub_host.native_launch import NativeLauncher
from agent_hub_host.advertisement import Advertisement
bridge=Bridge.__new__(Bridge);bridge.roots=[];bridge.engines={'codex','zai'}
bridge.launcher=NativeLauncher({'private_provider_homes':False,'routes':{'codex':{'provider':'codex','profile':'hub-shared-codex'}}})
bridge.publish_managed_readiness=lambda:None
published=[]
bridge.client=types.SimpleNamespace(heartbeat=lambda labels,engines,capabilities:published.append({'machine_id':'h1','connected':True,'engines':engines,'capabilities':capabilities}))
with patch('agent_hub_host.native_launch.shutil.which',return_value='/synthetic/installed'),patch('agent_hub_host.native_launch.codex_launch_wrapper',return_value='/synthetic/verified-wrapper'),patch.object(bridge.launcher,'codex_exec_readiness',return_value=None):
 bridge.heartbeat([],include_native_sessions=False)
 # Intake 2a10faf7 (f64e7341) reserves repo-identity:v1 and
 # workspace-preflight:v1 before the sheddable credential hints, so the
 # full/partial/resource-only overflow tiers shift down by those two slots
 # (was 29/30/31 before the reservation).
 for count in (27,28,29):
  tags=['tool:accepted-'+str(i) for i in range(count)]
  bridge.advertisement=Advertisement([],tags)
  bridge.heartbeat([],include_native_sessions=False)
print(json.dumps(published))
`;
  const child=spawnSync('python3',['-I','-S','-B','-c',script,fileURLToPath(new URL('../host',import.meta.url)),home],{
   encoding:'utf8',timeout:120_000,maxBuffer:65536,env:{HOME:home,TMPDIR:home,PATH:process.env.PATH || '/usr/bin:/bin'}});
  assert.equal(child.status,0,child.stderr);
  const [machine,fullDeclarations,partialDeclarations,resourceOnly]=JSON.parse(child.stdout);
  for(const [observed,count] of [[fullDeclarations,27],[partialDeclarations,28],[resourceOnly,29]] as const){
   assert.equal(observed.capabilities.length,32);
   assert.deepEqual(observed.capabilities.slice(0,count),Array.from({length:count},(_,i)=>'tool:accepted-'+i).sort());
   for(const marker of observed.capabilities.filter((v:string)=>v.startsWith('modes:')))
    assert.match(marker,/^modes:v1:(codex|zai):(i|hi)$/,'declarations are indivisible, never truncated pairs');
   // Intake 2a10faf7: the reserved protocol markers survive every overflow
   // tier instead of being shed with the engine tail.
   assert(observed.capabilities.includes('repo-identity:v1'),'reserved marker survives accepted-tag overflow');
   assert(observed.capabilities.includes('workspace-preflight:v1'),'reserved marker survives accepted-tag overflow');
  }
  assert(fullDeclarations.capabilities.includes('modes:v1:codex:i'));
  assert(fullDeclarations.capabilities.includes('modes:v1:zai:hi'));
  assert(partialDeclarations.capabilities.includes('modes:v1:codex:i'));
  assert(!partialDeclarations.capabilities.includes('modes:v1:zai:hi'));
  assert(!resourceOnly.capabilities.some((v:string)=>v.startsWith('modes:')),'full accepted tag budget leaves mode authority unknown');
  assert(machine.capabilities.includes('headless'),'existing global hint remains unchanged');
  assert(!machine.capabilities.includes('interactive:codex'),'modes:v1 supersedes the legacy hint (intake a59390a6: it evicted repo-identity:v1)');
  assert(machine.capabilities.includes('modes:v1:codex:i'));
  assert(machine.capabilities.includes('modes:v1:zai:hi'));
  assert(!machine.capabilities.includes('headless:codex'));
  assert(!machine.capabilities.includes('headless:zai'),'compact declaration avoids redundant legacy hints');
  // Flash is intentionally outside ordinary implement defaults; review is its supported source-audit purpose.
  // A stored zai-central row stays unselectable (No zai-central in the Hub picker), so only Codex can route here.
  const now=Date.now(),policy={version:1,candidates:[...hydrogenPolicy.candidates.filter((row:any)=>row.id==='codex-sol-medium'),
   {id:'zai-glm-5-3-flash',engine:'zai',model:'glm-5.3-flash',effort:'medium',account_id:'zai-central',weight:1,capabilities:[],enabled:true}]};
  const snapshot:RoutingSnapshot={policy,observed_at:now,machines:new Map([['h1',machine]]),accounts:new Map(
   ['codex','zai-central'].map(id=>[id,{account:{enabled:true},credential_usable:true,hosts:['h1'],...observed(80,now)}]))};
  assert.throws(()=>buildRoutingPool(snapshot,{interactive:false,purpose:'review'}),(error:any)=>error.code==='model_policy_unavailable','unready headless Codex is excluded and zai-central is never a fallback');
  assert.deepEqual(buildRoutingPool(snapshot,{interactive:true,purpose:'review'}).options.map(row=>row.value.engine).sort(),['codex']);
  assert.deepEqual(buildRoutingPool(snapshot,{interactive:true,with_goal:true,purpose:'review'}).options.map(row=>row.value.engine).sort(),['codex']);
  const onlyCodex={...snapshot,policy:{...policy,candidates:policy.candidates.filter((row:any)=>row.engine==='codex')}};
  assert.throws(()=>buildRoutingPool(onlyCodex,{interactive:false,purpose:'review'}),(error:any)=>error.code==='model_policy_unavailable');
  snapshot.machines.set('h1',{...machine,capabilities:['headless','interactive','effort']});
  assert.deepEqual(buildRoutingPool(snapshot,{interactive:false,purpose:'review'}).options.map(row=>row.value.engine).sort(),['codex']);
 }finally{rmSync(home,{recursive:true,force:true});}
});

test('engine mode declarations do not override unrelated global capabilities or legacy fallback',()=>{
 const snapshot=capabilitySnapshot(['headless','interactive:codex','headless:claude','effort','custom-global','modes:v1:codex:i','modes:v1:claude:h']);
 assert.deepEqual(buildRoutingPool(snapshot,{interactive:true,required_capabilities:['custom-global']}).options.map(row=>row.value.engine),['codex']);
 assert.deepEqual(buildRoutingPool(snapshot,{interactive:false}).options.map(row=>row.value.engine),['claude']);
 snapshot.machines.set('h1',{connected:true,engines:['codex','claude'],capabilities:['headless','interactive','effort']});
 assert.equal(buildRoutingPool(snapshot,{interactive:false}).options.length,2);
 assert.equal(buildRoutingPool(snapshot,{interactive:true}).options.length,2);
 snapshot.machines.set('h1',{connected:true,engines:['codex','claude'],capabilities:['headless','interactive:codex','interactive:claude','effort:codex','effort:claude']});
 assert.equal(buildRoutingPool(snapshot,{interactive:false}).options.length,2,'old mixed-marker heartbeat has no authoritative declaration');
 for(const unknown of ['modes:v2:codex:i','modes:v1:codex:','modes:v1:codex:ih','modes:v1:other:i']){
  snapshot.machines.set('h1',{connected:true,engines:['codex','claude'],capabilities:['headless','interactive','effort',unknown]});
  assert.equal(buildRoutingPool(snapshot,{interactive:false}).options.length,2,'unrecognized declarations do not redefine legacy hints');
 }
 snapshot.machines.set('h1',{connected:true,engines:['codex','claude'],capabilities:['headless','interactive','effort','modes:v1:codex:i','modes:v1:codex:hi']});
 assert.deepEqual(buildRoutingPool(snapshot,{interactive:false}).options.map(row=>row.value.engine),['claude'],'another positive declaration cannot heal a complete negative');
});

test('a pinned desktop can only receive advertised engines',async()=>{
 const policy=pool.filter(row=>['go-muse','claude-sonnet-medium'].includes(row.id));
 const env=poolEnv({'shared-go':true,claude:true},{'shared-go':90,claude:90},['antigravity','claude','codex','shell'],policy);
 const input={interactive:false,machine_id:'h1'};
 const picked=await pickModelRouteDetailed(env,input,()=>0);
 assert.equal(picked.route.engine,'claude');
 assert(picked.diagnostics.excluded.some(row=>row.policy_id==='go-muse'&&row.reason==='engine_not_advertised'));
 await assert.rejects(pickModelRoute(env,{...input,engine:'go'}),(error:any)=>
  error.code==='engine_not_advertised'&&JSON.parse(error.detail).machines.includes('h1'));
});

test('intake 62ccfa1e: an engine that failed its preflight check on a machine is routed around there, never a refusal',async()=>{
 const policy=pool.filter(row=>['go-muse','claude-sonnet-medium'].includes(row.id));
 const view=(unhealthy:unknown[])=>({idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({machine_id:'h1',connected:true,os:'linux',
  engines:['claude','go'],capabilities:['headless'],unhealthy_engines:unhealthy})})});
 const env=poolEnv({'shared-go':true,claude:true},{'shared-go':90,claude:90},['claude','go'],policy);
 const failed={engine:'go',reason:'engine_auth_check_unavailable',session_id:'s',failed_at:Date.now(),until:Date.now()+60_000};
 env.MACHINES=view([failed]);
 for(const draw of [0,0.5,0.99]){
  const picked=await pickModelRouteDetailed(env,{interactive:false,machine_id:'h1'},()=>draw);
  assert.equal(picked.route.engine,'claude','the unhealthy engine is never drawn on that machine');
  assert.deepEqual(picked.diagnostics.excluded.filter(row=>row.reason==='engine_unhealthy').map(row=>row.policy_id),['go-muse']);
 }
 const pinned=await pickModelRouteDetailed(env,{interactive:false,engine:'go'},()=>0);
 assert.equal(pinned.route.engine,'go','an explicit engine with nothing else left narrows, it does not refuse');
 assert(pinned.diagnostics.advisories?.some(row=>row.reason==='engine_unhealthy'));
 await assert.rejects(pickModelRoute(env,{interactive:false,engine:'go',require_healthy_engine:true}),
  (error:any)=>error.code==='engine_unhealthy');
 env.MACHINES=view([{...failed,until:Date.now()-1}]);
 const lapsed=await pickModelRouteDetailed(env,{interactive:false},()=>0);
 assert.equal(lapsed.diagnostics.excluded.some(row=>row.reason==='engine_unhealthy'),false,'an expired legacy hold restores the engine');
 // AC3: a gated entry stays active even hours after failed_at, until cleared by a real check.
 env.MACHINES=view([{engine:'go',reason:'engine_auth_check_unavailable',detail:'step=model_list failure=invalid_response',session_id:'s',failed_at:Date.now()-6*3600_000,gated:true}]);
 for(const draw of [0,0.5,0.99]){
  const picked=await pickModelRouteDetailed(env,{interactive:false,machine_id:'h1'},()=>draw);
  assert.equal(picked.route.engine,'claude','gated engine stays excluded past 30 minutes');
  assert.deepEqual(picked.diagnostics.excluded.filter(row=>row.reason==='engine_unhealthy').map(row=>row.policy_id),['go-muse']);
 }
});

test('intake f488c75c AC7: go-orin is routable above its 25% assistant reserve and fails closed at or below it',async()=>{
 const goOrinPolicy=[
  {id:'go-orin-muse',engine:'go',model:'opencode-go/muse-spark-1.3-contributor',account_id:'go-orin',weight:1,capabilities:[],enabled:true},
  {id:'claude-sonnet-medium',engine:'claude',model:'sonnet',effort:'medium',account_id:'claude',weight:1,capabilities:['effort'],enabled:true},
 ];
 // At 25% remaining (at reserve floor): hard-excluded with assistant_reserve.
 const atReserve=poolEnv({'go-orin':true,claude:true},{'go-orin':25,claude:80},['claude','go'],goOrinPolicy);
 const pickedAt=await pickModelRouteDetailed(atReserve,{interactive:false},()=>0);
 assert.equal(pickedAt.route.engine,'claude');
 assert.deepEqual(pickedAt.diagnostics.excluded.filter(r=>r.account_id==='go-orin').map(r=>r.reason),['assistant_reserve']);
 // Explicit engine:'go' also fails closed when go-orin is at or below reserve.
 await assert.rejects(()=>pickModelRouteDetailed(atReserve,{interactive:false,engine:'go'},()=>0),(err:any)=>err?.code==='model_policy_unavailable');
 // Above 25% (e.g. 60%): go-orin is eligible and weighted by surplus above reserve (60-25=35).
 const aboveReserve=poolEnv({'go-orin':true,claude:true},{'go-orin':60,claude:80},['claude','go'],goOrinPolicy);
 const pickedAbove=await pickModelRouteDetailed(aboveReserve,{interactive:false,engine:'go'},()=>0);
 assert.equal(pickedAbove.route.account_id,'go-orin');
 assert.equal(pickedAbove.route.policy_id,'go-orin-muse');
});

test('intake d3258fcc: claude engine_auth_expired routes around claude and refuses explicit opus/sonnet starts',async()=>{
 const policy=pool.filter(row=>['go-muse','claude-sonnet-medium','claude-opus-medium'].includes(row.id));
 const view=(unhealthy:unknown[],caps:string[]=['headless','effort'])=>({idFromName:(id:string)=>id,get:()=>({fetch:async()=>Response.json({
  machine_id:'h1',connected:true,os:'linux',engines:['claude','go'],capabilities:caps,unhealthy_engines:unhealthy})})});
 const env=poolEnv({'shared-go':true,claude:true},{'shared-go':90,claude:72},['claude','go'],policy);
 const expired={engine:'claude',reason:'engine_auth_expired',session_id:'heartbeat',failed_at:Date.now(),until:Date.now()+60_000};
 env.MACHINES=view([expired]);
 const picked=await pickModelRouteDetailed(env,{interactive:false,machine_id:'h1'},()=>0);
 assert.equal(picked.route.engine,'go');
 assert(picked.diagnostics.excluded.some(row=>row.reason==='engine_auth_expired'&&row.account_id==='claude'));
 for(const input of [{interactive:false,engine:'claude'},{interactive:false,model:'opus'},{interactive:false,model:'sonnet'}]){
  await assert.rejects(()=>pickModelRouteDetailed(env,input,()=>0),
   (err:any)=>err?.code==='engine_auth_expired'&&err?.status===503);
 }
 env.MACHINES=view([],['headless','effort','auth:expired:l:claude']);
 await assert.rejects(()=>pickModelRouteDetailed(env,{interactive:false,model:'opus'},()=>0),
  (err:any)=>err?.code==='engine_auth_expired'&&err?.status===503);
 const managed=await pickModelRouteDetailed(env,{interactive:false,engine:'claude',model:'opus',effort:'medium',managed_credential_label:'hub-claude'},()=>0);
 assert.equal(managed.route.policy_id,'claude-opus-medium');
});

test('model picker automatically prefers the latest generation per engine and family',async()=>{
 const policy=[
  {id:'codex-sol-61',engine:'codex',model:'gpt-6.1-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
  {id:'codex-sol-62',engine:'codex',model:'gpt-6.2-sol',effort:'medium',account_id:'codex',weight:1,capabilities:[],enabled:true},
  {id:'glm-53',engine:'zcodex',model:'glm-5.3',effort:'medium',account_id:'zai-central',weight:1,capabilities:[],enabled:true},
  {id:'glm-54',engine:'zcodex',model:'glm-5.4',effort:'medium',account_id:'zai-central',weight:1,capabilities:[],enabled:true},
 ];
 const env=poolEnv({codex:true,'zai-central':true},{codex:90,'zai-central':90},['codex','zcodex'],policy);
 for(const draw of [0,0.5,0.99]){
  const picked=await pickModelRouteDetailed(env,{interactive:false},()=>draw);
  assert.ok(['gpt-6.2-sol','glm-5.4'].includes(picked.route.model),`unexpected older generation ${picked.route.model}`);
  assert.ok(!picked.diagnostics.pool.some(row=>row.model==='gpt-6.1-sol'||row.model==='glm-5.3'));
 }
 const codexOnly=await pickModelRouteDetailed(env,{interactive:false,engine:'codex'},()=>0);
 assert.equal(codexOnly.route.model,'gpt-6.2-sol');
 const explicitOlder=await pickModelRouteDetailed(env,{interactive:false,model:'gpt-6.1-sol'},()=>0);
 assert.equal(explicitOlder.route.model,'gpt-6.1-sol');
});
