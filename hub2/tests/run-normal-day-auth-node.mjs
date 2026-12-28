// Actual OIDC browser flow and thin CLI served by the Node runtime.
import assert from 'node:assert/strict';
import { webcrypto, createHash } from 'node:crypto';
import { resolve } from 'node:path';
import { spawn } from 'node:child_process';
import { readFile, writeFile, mkdir, mkdtemp, stat } from 'node:fs/promises';
import { createFixture, makeTempDir } from './node-fixture.mjs';
const root = resolve(import.meta.dirname, '../..');
const sourceNames = ['auth', 'control-auth', 'control-do', 'worker', 'mcp'];
const sourceHashes = async () => Object.fromEntries(await Promise.all(sourceNames.map(async n => [n, createHash('sha256').update(await readFile(resolve(root, 'hub2/src/' + n + '.ts'))).digest('hex')])));
const beforeHashes = await sourceHashes();
const bootstrap = 'synthetic-auth-fixture-bootstrap-0000000000';
const { default: authWorker, CoreControl, CoreProject, CoreMachine, CoreAccount, CoreMailbox } = await import('./normal-day-auth-worker.ts');
const spec = {
  root,
  entry: authWorker,
  classes: { CONTROL: CoreControl, PROJECTS: CoreProject, MACHINES: CoreMachine, ACCOUNTS: CoreAccount, MAILBOXES: CoreMailbox },
  env: { HUB2_DEV_OPERATOR_TOKEN:bootstrap,AUTH_BASE_URL:'https://oidc.fixture',AUTH_CLIENT_ID:'hub2-auth-test',AUTH_CALLBACK_URL:'https://hub.fixture/auth/callback',AUTH_ISSUER:'https://oidc.fixture',AUTH_JWKS_URL:'https://oidc.fixture/jwks',HUB_ADMINS:'allowed@example.test' },
};
let fixture = await createFixture(spec);
let base, results = [];
const key=await webcrypto.subtle.generateKey({name:'RSASSA-PKCS1-v1_5',modulusLength:2048,publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['sign','verify']);
const jwk={...await webcrypto.subtle.exportKey('jwk',key.publicKey),kid:'fixture-key',alg:'RS256',use:'sig'};
async function call(path,method='GET',body,headers={}){return fetch(base+path,{method,redirect:'manual',headers:{'Content-Type':'application/json',...headers},...(body===undefined?{}:{body:JSON.stringify(body)})});}
const cookie=r=>r.headers.getSetCookie().map(s=>s.split(';')[0]).filter(s=>!s.endsWith('=')).join('; ');
async function signed(claims,invalid=false){const h=Buffer.from(JSON.stringify({alg:'RS256',kid:'fixture-key'})).toString('base64url'),p=Buffer.from(JSON.stringify(claims)).toString('base64url'),sig=Buffer.from(await webcrypto.subtle.sign('RSASSA-PKCS1-v1_5',key.privateKey,Buffer.from(h+'.'+p))).toString('base64url');return h+'.'+p+'.'+(invalid?'bad-signature':sig);}
async function login(patch={},invalid=false,returnTo='/',upstream=false){const prefix=upstream?'/_fixture/upstream':'',response=await call(prefix+'/auth/login?return_to='+encodeURIComponent(returnTo),'GET',undefined,upstream?{'x-hub2-public-origin':'https://attacker.invalid'}:{});assert.equal(response.status,302,'login '+await response.clone().text());const location=new URL(response.headers.get('Location')),state=location.searchParams.get('state'),nonce=location.searchParams.get('nonce');assert.equal(location.searchParams.get('code_challenge_method'),'S256');const redirectUri=location.searchParams.get('redirect_uri');const jwt=await signed({sub:'fixture-user',email:'allowed@example.test',email_verified:true,iss:'https://oidc.fixture',aud:'hub2-auth-test',nonce,token_use:'id',exp:Math.floor(Date.now()/1000)+3600,...patch},invalid);assert.equal((await call('/_fixture/provider','POST',{jwks:{keys:[jwk]},challenge:location.searchParams.get('code_challenge'),token:jwt},{Authorization:'Bearer '+bootstrap})).status,200);return{state,cookie:cookie(response),redirectUri,path:prefix+'/auth/callback?state='+encodeURIComponent(state)+'&code=fixture-code'};}
async function cliRoundtrip(sessionCookie,csrf){
 assert.equal((await call('/_fixture/use-actual-origin','POST',{}, {Authorization:'Bearer '+bootstrap})).status,200);
 await mkdir(resolve(root,'.local/tmp'),{recursive:true});const directory=await mkdtemp(resolve(root,'.local/tmp/auth-cli-')),config=resolve(directory,'credentials.json');
 const env={...process.env,PYTHONPATH:resolve(root,'hub2/host')};delete env.HUB2_TOKEN;
 async function command(action,approve=false){let out='',err='',approval,approvalError;const child=spawn('python3',['-m','agent_hub_host.cli','--server',base,'--config',config,'auth',action,...(action==='login'?['--no-browser']:[])],{cwd:root,env,stdio:['ignore','pipe','pipe']});const timer=setTimeout(()=>child.kill(),20000);
  child.stdout.on('data',b=>out+=b);child.stderr.on('data',b=>{err+=b;if(approve&&!approval){const match=err.match(/https?:\/\/[^\s]+\/device\?user_code=([A-Za-z0-9_%=-]+)/);if(match)approval=(async()=>{const response=await call('/api/device/approve','POST',{user_code:decodeURIComponent(match[1])},{Cookie:sessionCookie,'x-csrf-token':csrf});assert.equal(response.status,200);})().catch(e=>{approvalError=e;child.kill();});}});
  const code=await new Promise((resolve,reject)=>{child.once('error',reject);child.once('close',resolve);});clearTimeout(timer);if(approval)await approval;if(approvalError)throw approvalError;if(code!==0)await writeFile(resolve(root,'.local/tmp/hub2-auth-cli-failure-private.txt'),out+'\n'+err,{mode:0o600});assert.equal(code,0,'CLI '+action+' failed (output kept private)');if(approve)assert(approval,'CLI must print only the public approval URL');return{out,err};
 }
 const logged=await command('login',true),credentials=JSON.parse(await readFile(config,'utf8'));assert.equal((await stat(config)).mode&0o777,0o600);assert(credentials.token&&credentials.refresh_token);assert(!logged.out.includes(credentials.token)&&!logged.err.includes(credentials.token)&&!logged.out.includes(credentials.refresh_token)&&!logged.err.includes(credentials.refresh_token));
 assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+credentials.token})).status,200);
 const refreshed=await command('refresh'),newer=JSON.parse(await readFile(config,'utf8'));assert.notEqual(newer.token,credentials.token);assert.notEqual(newer.refresh_token,credentials.refresh_token);assert(!refreshed.out.includes(newer.token)&&!refreshed.err.includes(newer.refresh_token));assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+credentials.token})).status,401);
 await command('logout');const gone=JSON.parse(await readFile(config,'utf8'));assert(!gone.token&&!gone.refresh_token);assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+newer.token})).status,401);
}
async function test(name,fn){try{await fn();results.push({name,passed:true});}catch(e){results.push({name,passed:false,error:String(e.stack)});}}
try{
base = fixture.origin;
 await test('OIDC callback requires browser-bound one-use state',async()=>{const l=await login();assert.equal((await call(l.path)).status,400);const good=await call(l.path,'GET',undefined,{Cookie:l.cookie});assert.equal(good.status,303);assert.equal((await call(l.path,'GET',undefined,{Cookie:l.cookie})).status,400);});
 await test('callback failures produce fixed server diagnostics and a generic public error',async()=>{
  const logs=[],warn=console.warn;
  console.warn=(...args)=>logs.push(args);
  try{
   const exchange=await login();
   const rejected=await call(exchange.path.replace('fixture-code','sensitive-fixture-code'),'GET',undefined,{Cookie:exchange.cookie});
   assert.equal(rejected.status,400);
   assert.deepEqual(await rejected.json(),{error:'authentication_failed'});
   const unknown=await login({email:'sensitive-fixture@example.test'});
   const refused=await call(unknown.path,'GET',undefined,{Cookie:unknown.cookie});
   assert.equal(refused.status,400);
   assert.deepEqual(await refused.json(),{error:'authentication_failed'});
   assert.deepEqual(logs,[
    ['[hub2] OAuth callback failed',JSON.stringify({stage:'token_exchange',reason:'provider_request_refused',provider_status:400})],
    ['[hub2] OAuth callback failed',JSON.stringify({stage:'identity_token',reason:'email_not_allowlisted'})],
   ]);
  }finally{console.warn=warn;}
 });
 await test('configured callback origin works when proxy request host differs',async()=>{const returnTo='/device?user_code=fixture-code',l=await login({},false,returnTo,true);assert.equal(l.redirectUri,'https://hub.fixture/auth/callback');const callback=await call(l.path,'GET',undefined,{Cookie:l.cookie});assert.equal(callback.status,303);assert.equal(callback.headers.get('Location'),returnTo);});
 await test('callback return targets reject controls and stay same origin',async()=>{for(const target of['/\t/evil.example','/%09/evil.example','/%2509/evil.example','//evil.example','/%5c/evil.example','/\r\nLocation: https://evil.invalid'])assert.equal((await call('/auth/login?return_to='+encodeURIComponent(target))).status,400,'unsafe return target must be rejected');const path='/intakes?project=owner%2Frepo#details',l=await login({},false,path),r=await call(l.path,'GET',undefined,{Cookie:l.cookie});assert.equal(r.status,303);assert.equal(r.headers.get('Location'),path);assert.equal(new URL(r.headers.get('Location'),'https://hub.fixture').origin,'https://hub.fixture');});
 for(const[name,patch,invalid]of[['issuer',{iss:'https://evil.invalid'},false],['audience',{aud:'other-client'},false],['nonce',{nonce:'forged'},false],['email',{email:'unlisted@example.test'},false],['signature',{},true],['expired',{exp:Math.floor(Date.now()/1000)-1},false]])await test('reject wrong '+name,async()=>{const l=await login(patch,invalid);assert.equal((await call(l.path,'GET',undefined,{Cookie:l.cookie})).status,400);});
 await test('secure cookie and CSRF device approval, bearer rotation and revocation',async()=>{
  const l=await login(),callback=await call(l.path,'GET',undefined,{Cookie:l.cookie});assert.equal(callback.status,303);assert(callback.headers.getSetCookie().some(c=>c.startsWith('hub2_session=')&&c.includes('HttpOnly')&&c.includes('Secure')&&c.includes('SameSite=Lax')));const sessionCookie=cookie(callback);
  const session=await call('/auth/session','GET',undefined,{Cookie:sessionCookie});assert.equal(session.status,200);const identity=await session.json();assert.equal(identity.actor.id,'human:fixture-user');
  const cookieBody=await call('/api/messages','POST',{recipient:'human:fixture-user',body:'Cookie authority must preserve the original mutation body',key:'cookie-body-preserved'},{Cookie:sessionCookie,'x-csrf-token':identity.csrf_token});assert.equal(cookieBody.status,201);assert.equal((await cookieBody.json()).message.body,'Cookie authority must preserve the original mutation body');
  const metric=async()=>(await(await call('/_fixture/auth-metrics','GET',undefined,{Authorization:'Bearer '+bootstrap})).json()).counts;
  const authority={actor_id:identity.actor.id,generation:identity.actor.generation};
  const before=await metric();assert.equal((await call('/_fixture/authority','POST',authority,{Authorization:'Bearer '+bootstrap})).status,200);const small=await metric();
  assert.equal((await call('/_fixture/auth-history','POST',{}, {Authorization:'Bearer '+bootstrap})).status,200);const largeBefore=await metric();assert.equal((await call('/_fixture/authority','POST',authority,{Authorization:'Bearer '+bootstrap})).status,200);const largeAfter=await metric();assert(largeAfter.rows_read-largeBefore.rows_read<=small.rows_read-before.rows_read+1,'authorization must remain indexed after credential history');
  assert.equal((await call('/_fixture/narrow-browser','POST',{narrow:true},{Authorization:'Bearer '+bootstrap})).status,200);assert.equal((await call('/_fixture/authority','POST',{...authority,scope:'repos:read'},{Authorization:'Bearer '+bootstrap})).status,403);assert.equal((await call('/_fixture/narrow-browser','POST',{narrow:false},{Authorization:'Bearer '+bootstrap})).status,200);
  const device=await call('/api/device/code','POST',{client_id:'fixture-cli'});assert.equal(device.status,200);const d=await device.json();
  assert.equal((await call('/api/device/approve','POST',{user_code:d.user_code},{Cookie:sessionCookie})).status,403);
  assert.equal((await call('/api/device/approve','POST',{user_code:d.user_code},{Cookie:sessionCookie,'x-csrf-token':identity.csrf_token,Origin:'https://evil.invalid'})).status,403);
  assert.equal((await call('/api/device/approve','POST',{user_code:d.user_code},{Cookie:sessionCookie,'x-csrf-token':identity.csrf_token,Origin:'https://hub.fixture'})).status,200);
  await test('device page prefills the code and rejects empty or unknown approvals loudly',async()=>{
   const fresh=await call('/api/device/code','POST',{client_id:'fixture-prefill'});assert.equal(fresh.status,200);const f=await fresh.json();
   const page=await call('/device?user_code='+encodeURIComponent(f.user_code),'GET',undefined,{Cookie:sessionCookie});assert.equal(page.status,200);
   const html=await page.text();assert(html.includes('value="'+f.user_code+'"'),'device page must prefill user_code from the URL');
   const legacy=await call('/device?code='+encodeURIComponent(f.user_code),'GET',undefined,{Cookie:sessionCookie});assert.equal(legacy.status,200);
   assert((await legacy.text()).includes('value="'+f.user_code+'"'),'device page must accept the legacy code parameter');
   const bare=await call('/device','GET',undefined,{Cookie:sessionCookie});assert.equal(bare.status,200);
   assert(!(await bare.text()).includes('value="'+f.user_code+'"'),'device page without a code must not prefill another code');
   const bad=async(body)=>{const r=await call('/api/device/approve','POST',body,{Cookie:sessionCookie,'x-csrf-token':identity.csrf_token,Origin:'https://hub.fixture'});return[r.status,await r.json()];};
   assert.deepEqual(await bad({}),[400,{error:'missing_user_code'}]);
   assert.deepEqual(await bad({user_code:''}),[400,{error:'invalid_user_code'}]);
   assert.deepEqual(await bad({user_code:'   '}),[400,{error:'invalid_user_code'}]);
   assert.deepEqual(await bad({user_code:'NOT-A-REAL-CODE'}),[404,{error:'unknown_or_expired_code'}]);
   const form=async(params)=>fetch(base+'/api/device/approve',{method:'POST',redirect:'manual',headers:{Cookie:sessionCookie,Origin:'https://hub.fixture','Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({csrf_token:identity.csrf_token,...params}).toString()});
   for(const params of [{}, {user_code:''}, {user_code:'NOT-A-REAL-CODE'}]){
    const r=await form(params);assert([400,404].includes(r.status),'form approve failure must be loud, got '+r.status);
    const text=await r.text();assert.match(r.headers.get('content-type'),/text\/html/);assert(!text.includes('CLI authorized'),'form approve failure must never claim authorized');
   }
   assert.equal((await call('/api/device/approve','POST',{user_code:'  '+f.user_code+'  '},{Cookie:sessionCookie,'x-csrf-token':identity.csrf_token,Origin:'https://hub.fixture'})).status,200);
  });
  const issued=await call('/api/device/token','POST',{device_code:d.device_code});assert.equal(issued.status,200);const tokens=await issued.json();assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+tokens.access_token})).status,200);
  const bearer={Authorization:'Bearer '+tokens.access_token};
  assert.equal((await call('/api/fleet','GET',undefined,bearer)).status,200);assert.equal((await call('/api/sessions','GET',undefined,bearer)).status,200);
  for(const method of ['initialize','tools/list']){const r=await call('/mcp','POST',{jsonrpc:'2.0',id:1,method,params:{}},bearer);assert.equal(r.status,200);assert((await r.json()).result);}
  const tool=await call('/mcp','POST',{jsonrpc:'2.0',id:2,method:'tools/call',params:{name:'repos_list',arguments:{}}},bearer);assert.equal(tool.status,200);assert.equal((await tool.json()).result.isError,false);
  const mcpCall=async(name,args)=>{const r=await call('/mcp','POST',{jsonrpc:'2.0',id:3,method:'tools/call',params:{name,arguments:args}},bearer);assert.equal(r.status,200);return(await r.json()).result;};
  const msg=await mcpCall('msg_send',{to_actor:'human:fixture-user',body:'corealias',idempotency_key:'corealias'});assert.equal(msg.isError,false);const message=JSON.parse(msg.content[0].text).message;
  assert.equal((await mcpCall('msg_show',{id:message.id})).isError,false);assert.equal((await mcpCall('msg_ack',{id:message.id,lease_epoch:message.epoch})).isError,false);
  assert.equal((await mcpCall('msg_reply',{reply_to:message.id,body:'replyalias',idempotency_key:'replyalias'})).isError,false);assert.equal((await mcpCall('msg_inbox',{limit:1})).isError,false);
  assert.equal((await mcpCall('msg_send',{to_actor:'human:fixture-user',body:'metadatarefusal',idempotency_key:'unsupported',ref:'not-supported'})).isError,true);
  assert.equal((await call('/api/messages?as=ungranted','POST',{recipient:'human:fixture-user',body:'refused',key:'no-grant'},bearer)).status,404);
  assert.equal((await call('/api/device/token','POST',{device_code:d.device_code})).status,400);
  assert.equal((await call('/_fixture/expire-credential','POST',{token:tokens.access_token},{Authorization:'Bearer '+bootstrap})).status,200);assert.equal((await call('/api/repos','GET',undefined,bearer)).status,401);
  const refreshed=await call('/api/token/refresh','POST',{refresh_token:tokens.refresh_token});assert.equal(refreshed.status,200);const newer=await refreshed.json();
  assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+tokens.access_token})).status,401);
  // A refresh whose answer was lost: the replaced token fetches the identical pair again (no second rotation).
  const refresh=async token=>{const r=await call('/api/token/refresh','POST',{refresh_token:token});return{status:r.status,body:await r.json()};};
  const again=await refresh(tokens.refresh_token);assert.equal(again.status,200);assert.equal(again.body.access_token,newer.access_token);assert.equal(again.body.refresh_token,newer.refresh_token);
  assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+newer.access_token})).status,200);
  // Only the immediately replaced token is honoured: after the next rotation the older one is dead.
  const third=await refresh(newer.refresh_token);assert.equal(third.status,200);assert.notEqual(third.body.refresh_token,newer.refresh_token);
  assert.equal((await refresh(tokens.refresh_token)).status,401);assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+newer.access_token})).status,401);
  const thirdAgain=await refresh(newer.refresh_token);assert.equal(thirdAgain.status,200);assert.equal(thirdAgain.body.refresh_token,third.body.refresh_token);
  // A forged token and a replay after the window both fail; the pair the client holds keeps working.
  assert.equal((await refresh('f'.repeat(64))).status,401);
  assert.equal((await call('/_fixture/expire-credential','POST',{token:third.body.access_token},{Authorization:'Bearer '+bootstrap})).status,200);
  assert.equal((await refresh(newer.refresh_token)).status,401);
  const fourth=await refresh(third.body.refresh_token);assert.equal(fourth.status,200);
  // Revocation ends the window at once.
  assert.equal((await call('/api/token/revoke','POST',{}, {Authorization:'Bearer '+fourth.body.access_token})).status,200);
  assert.equal((await refresh(third.body.refresh_token)).status,401);assert.equal((await refresh(fourth.body.refresh_token)).status,401);
  Object.assign(newer,fourth.body);
  assert.equal((await call('/api/repos','GET',undefined,{Authorization:'Bearer '+newer.access_token})).status,401);
  assert.equal((await call('/api/repos','GET',undefined,{Cookie:sessionCookie,Authorization:'Bearer invalid'})).status,401);
  if(process.env.HUB2_AUTH_CLI)await test('actual thin CLI login approval refresh and logout',()=>cliRoundtrip(sessionCookie,identity.csrf_token));
  assert.equal((await call('/_fixture/seed-expired','POST',{}, {Authorization:'Bearer '+bootstrap})).status,200);const gcBefore=await metric();assert.equal((await call('/auth/session','GET',undefined,{Cookie:sessionCookie})).status,200);const gcAfter=await metric();assert(gcAfter.rows_read-gcBefore.rows_read<400,'cleanup must remain bounded');const expired=await(await call('/_fixture/expired-counts','GET',undefined,{Authorization:'Bearer '+bootstrap})).json();assert.deepEqual(expired,{auth_login_states:75,auth_devices:75,auth_rate:75});
  assert.equal((await call('/auth/logout','POST',{}, {Cookie:sessionCookie,'x-csrf-token':identity.csrf_token})).status,200);
  assert.equal((await call('/auth/session','GET',undefined,{Cookie:sessionCookie})).status,401);
 });
 const stable=JSON.stringify(beforeHashes)===JSON.stringify(await sourceHashes());const report={passed:stable&&results.every(x=>x.passed),source_stable:stable,source_hashes:beforeHashes,engine:'node sqlite with actual RSA signature and mock OIDC transport',results};if(process.env.HUB2_AUTH_REPORT)await writeFile(process.env.HUB2_AUTH_REPORT,JSON.stringify(report,null,2)+'\n');console.log(JSON.stringify(report));if(!report.passed)process.exitCode=1;
}finally{await fixture.dispose();}
