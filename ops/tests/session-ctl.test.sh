#!/usr/bin/env bash
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
# Runtime commands below see disposable HOME and fake CLI executables; the
# original file-only Git fixture remains real Git under that disposable HOME. No provider,
# systemd, auth/profile or production process is contacted by this test suite.
python3 - "$repo" <<'PY_TESTS'
import contextlib,datetime,json,os,pathlib,shutil,signal,stat,subprocess,sys,tempfile,time,unittest
os.umask(0o077)
REPO=pathlib.Path(sys.argv[1]);CTL=REPO/'ops/lib/session-ctl.sh'

@contextlib.contextmanager
def owned_fixture_parent(repo, supplied):
 # No global TMPDIR rewrite. A supplied parent is used only if already trusted.
 fds=[];created=[];run=None;run_identity=None;parent=None
 def opened(path):
  path=pathlib.Path(path)
  if not path.is_absolute():raise RuntimeError('test_tmpdir_untrusted')
  fd=os.open('/',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);fds.append(fd)
  for part in path.parts[1:]:
   if part in ('.','..'):raise RuntimeError('test_tmpdir_untrusted')
   fd=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);fds.append(fd)
   st=os.fstat(fd)
   if st.st_uid not in (0,os.getuid()) or st.st_mode&0o022:raise RuntimeError('test_tmpdir_untrusted')
  return fd
 try:
  if supplied is not None:
   opened(supplied);yield pathlib.Path(supplied);return
  fd=opened(repo)
  for name in ('.local','tmp'):
   made=False
   try:os.mkdir(name,mode=0o700,dir_fd=fd);made=True
   except FileExistsError:pass
   child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);fds.append(child);st=os.fstat(child)
   if st.st_uid!=os.getuid() or st.st_mode&0o022:raise RuntimeError('test_tmpdir_untrusted')
   if made:created.append((fd,name,st.st_dev,st.st_ino))
   fd=child
  parent=fd
  run=pathlib.Path(tempfile.mkdtemp(prefix='ops-managed-run-',dir=pathlib.Path(repo)/'.local/tmp'))
  st=run.lstat();run_identity=(st.st_dev,st.st_ino)
  if st.st_uid!=os.getuid() or not stat.S_ISDIR(st.st_mode) or st.st_mode&0o777!=0o700:raise RuntimeError('test_tmpdir_untrusted')
  yield run
 finally:
  try:
   if run is not None:
    st=os.stat(run.name,dir_fd=parent,follow_symlinks=False)
    if (st.st_dev,st.st_ino)!=run_identity or st.st_uid!=os.getuid() or not stat.S_ISDIR(st.st_mode):raise RuntimeError('test_tmpdir_cleanup_unconfirmed')
    shutil.rmtree(run.name,dir_fd=parent)
   for fd,name,device,inode in reversed(created):
    st=os.stat(name,dir_fd=fd,follow_symlinks=False)
    if (st.st_dev,st.st_ino)!=(device,inode) or st.st_uid!=os.getuid() or not stat.S_ISDIR(st.st_mode):raise RuntimeError('test_tmpdir_cleanup_unconfirmed')
    os.rmdir(name,dir_fd=fd) # empty-only; never recursively remove shared parents
  finally:
   for fd in reversed(fds):os.close(fd)

FAKE=r'''#!/usr/bin/env python3
import hashlib,json,os,pathlib,sys
args=sys.argv[1:];name=pathlib.Path(sys.argv[0]).name;root=pathlib.Path(os.environ['FAKE']);log=root/(name+'.jsonl')
with log.open('a') as f:f.write(json.dumps(args)+'\n')
def option(k):return args[args.index(k)+1]
def stable(prefix,project,intake,key):
 h=hashlib.sha256(json.dumps([prefix,project,intake,key],separators=(',',':')).encode()).hexdigest();return h[:8]+'-'+h[8:12]+'-5'+h[13:16]+'-a'+h[17:20]+'-'+h[20:32]
def load():return json.loads((root/'session.json').read_text())
def save(s):(root/'session.json').write_text(json.dumps(s))
if name=='a':
 if args[0]=='list':print((root/'legacy.json').read_text());sys.exit(0)
 if args[0]=='capture':print((root/'screen.txt').read_text());sys.exit(0)
 if args[0]=='send':sys.exit(0)
 if args[0]=='status':
  def running(pid):
   try:return open('/proc/%d/stat'%pid).read().rsplit(')',1)[1].split()[0]!='Z'
   except (OSError,TypeError):return False
  for s in json.loads((root/'legacy.json').read_text()):
   if s['id']==args[1]:print(json.dumps({**s,'worker_alive':running(s.get('worker_pid'))}));sys.exit(0)
  sys.exit(1)
 # The 29 Nov zombie: `a kill` printed success while the worker kept running.
 if args[0]=='kill' and os.environ.get('FAKE_KILL_NOOP')=='1':print('killed');sys.exit(0)
 if args[0]=='forget' and os.environ.get('FAKE_FORGET_OK')=='1':
  (root/'legacy.json').write_text(json.dumps([s for s in json.loads((root/'legacy.json').read_text()) if s['id']!=args[1]]));sys.exit(0)
 sys.exit(97) # new native launch, engines, kill or forget is a failure
if name=='git':
 if args[0]=='-C':directory=pathlib.Path(args[1]);args=args[2:]
 if args[:2]==['worktree','add']:
  target=pathlib.Path(args[3]);(target/'.git/info').mkdir(parents=True,exist_ok=True);(target/'.git/info/exclude').touch()
 elif args[:2]==['rev-parse','--git-path']:print(directory/'.git/info/exclude')
 elif args[:2]==['rev-parse','--short']:print('abc1234')
 sys.exit(0)
if name in ('gh','systemctl','systemd-run'):sys.exit(96)
if name!='hub':sys.exit(98)
# Operator credential: FAKE_AUTH=ok|expired|revoked. A rejected credential fails
# every other call the way the real CLI does (generic text, no status code).
if args[:2]==['auth','status']:
 mode=os.environ.get('FAKE_AUTH','')
 # The live CLI leaves the first probe after a timed-out call unanswered.
 flaky=root/'auth-unanswered'
 if flaky.exists() and int(flaky.read_text())>0:flaky.write_text(str(int(flaky.read_text())-1));mode=''
 if mode=='ok':print(json.dumps({'logged_in':True,'base_url':'https://hub.invalid','email':'operator@example.invalid'}));sys.exit(0)
 if mode in ('expired','revoked','never_logged_in','unlisted'):print(json.dumps({'logged_in':False,'state':mode}));sys.exit(1)
 if mode=='list':print('[]');sys.exit(0)
 print('Status operation failed; check authentication and filters.',file=sys.stderr);sys.exit(1)
if os.environ.get('FAKE_AUTH') in ('expired','revoked'):
 print('Session operation failed (RuntimeError); check authentication, session permissions and current versions.',file=sys.stderr);sys.exit(1)
if args[:2]==['intake','list']:
 if not os.environ.get('FAKE_INTAKES'):sys.exit(1)
 st=option('--status');print(json.dumps({'items':[{'id':'i-'+st,'project':option('--project'),'title':'t '+st,'status':st,'text':'private body'}],'next':None}));sys.exit(0)
if args and args[0]=='quota':
 q=os.environ.get('FAKE_QUOTA')
 if not q:sys.exit(1)
 print(q);sys.exit(0)
if args and args[0]=='models':
 m=os.environ.get('FAKE_MODELS')
 if not m:sys.exit(1)
 print(m);sys.exit(0)
if args[:2]==['sessions','start']:
 if os.environ.get('FAKE_STALE_CLI_NOTE')=='1':
  print("Note: this hub CLI build (aaa) differs from the deployed CLI (bbb); run 'hub update'.",file=sys.stderr)
 if os.environ.get('FAKE_START_WORKSPACE_400')=='1':
  # Simulate Hub2 committing picker_draws(operation_id, engine) before workspace-preflight 400.
  (root/'picker-draw.json').write_text(json.dumps({'key':option('--key'),'engine':option('--engine')}))
  print('Session HTTP request failed with status 400 (workspace_unavailable)',file=sys.stderr);sys.exit(1)
 if (root/'picker-draw.json').exists():
  draw=json.loads((root/'picker-draw.json').read_text())
  if draw['key']==option('--key') and draw['engine']!=option('--engine'):
   print('Session HTTP request failed with status 409 (picker_draw_conflict)',file=sys.stderr);sys.exit(1)
 refused_400={x.strip() for x in os.environ.get('FAKE_START_400_ENGINES','').split(',') if x.strip()}
 if '--engine' in args and option('--engine') in refused_400:
  # The inactive-family check runs before picker_draws or dispatch writes.
  if not (root/'session.json').exists():save({'id':'unrelated'})
  if not (root/'dispatch.json').exists():
   task=dict(id=option('--intake-task-id'),project=option('--repo'),status='open',session_id=None)
   proof=os.environ.get('FAKE_INTAKE_PROOF')
   if proof in ('previous','same','running'):
    sid='991b3001-542d-5166-ad2d-df2cc1dd41e5'
    if proof=='same':sid=stable('hub2-start-session-v1',task['project'],task['id'],option('--key'))
    task.update(status='failed',session_id=sid,dispatch=dict(id=sid,state='running' if proof=='running' else 'failed',attempt_operation_id='f8e1b9c6-1234-4123-a123-123456789012:0'))
   if proof=='active_dispatch':task.update(dispatch={'state':'pending'})
   if proof=='missing_session_field':del task['session_id']
   (root/'dispatch.json').write_text(json.dumps({'intake':task}))
  hint=os.environ.get('FAKE_HINT_KEY',option('--key'))
  print('Session HTTP request failed with status 400 (model_family_not_active); stage: start; detail: inactive (reconcile with --key '+hint+' via show/commands)',file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_START_REJECT')=='1':sys.exit(1)
 if os.environ.get('FAKE_START_ASSIGNED')=='1':print('Session HTTP request failed with status 409 (intake_already_assigned)',file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_START_REJECT_ONCE')=='1' and not (root/'start-rejected').exists():
  (root/'start-rejected').touch();sys.exit(1)
 key=option('--key');project=option('--repo');intake=option('--intake-task-id');workspace=option('--cwd')
 digest=hashlib.sha256(json.dumps({'intake_id':intake,'project_id':project},sort_keys=True).encode()).hexdigest()
 # An explicit --cwd runs exactly there (Hub exact_cwd); nested is the older Hub shape.
 resolved=workspace
 if os.environ.get('FAKE_WORKSPACE_MODE')=='nested':resolved=workspace+'/.local/hub-worktrees/'+digest
 if os.environ.get('FAKE_WORKSPACE_MODE')=='retained':resolved='/retained/original/checkout/.local/hub-worktrees/'+digest
 s=dict(id=stable('hub2-start-session-v1',project,intake,key),operation_id=stable('hub2-start-operation-v1',project,intake,key),project_id=project,intake_id=intake,machine_id=option('--machine'),epoch=7,native_id='12345678-1234-4123-a123-123456789012',managed=True,state='running',requested_workspace=workspace,workspace=resolved)
 save(s)
 if 'FAKE_SAVED_400' in os.environ:
  print('Session HTTP request failed with status 400'+os.environ['FAKE_SAVED_400'],file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_START_LOST')=='1':sys.exit(124)
 print(json.dumps({'session':s}));sys.exit(0)
if args[:2]==['sessions','show']:
 if os.environ.get('FAKE_SHOW_FAIL')=='1':sys.exit(124)
 if os.environ.get('FAKE_SHOW_HIDDEN')=='1':
  print('Session HTTP request failed with status 404 (session_not_found)',file=sys.stderr);sys.exit(1)
 s=load();case=os.environ.get('FAKE_FOREIGN','')
 ended=root/'ended.json'
 if ended.exists() and args[2] in json.loads(ended.read_text()):
  print(json.dumps({'session':json.loads(ended.read_text())[args[2]]}));sys.exit(0)
 if os.environ.get('FAKE_PUBLIC_STARTUP')=='1':
  if not (root/'pending-claim').exists():
   (root/'pending-claim').touch();s.update(state='pending',dispatch_state='claimed',native_id=None)
  elif not (root/'pending-bound').exists():
   (root/'pending-bound').touch();s.update(state='pending',dispatch_state='native_bound')
 if os.environ.get('FAKE_FIRST_SHOW_CLAIMED')=='1' and not (root/'claimed').exists():
  (root/'claimed').touch();s.update(state='claimed',native_id=None)
 if (root/'dispatch.json').exists() and args[2]!=s['id']:
  code=os.environ.get('FAKE_404_CODE','route_not_found')
  print(f'Session HTTP request failed with status 404 ({code})',file=sys.stderr);sys.exit(1)
 if case=='intake':s['intake_id']='ffffffff-1234-4123-a123-123456789012'
 if case=='native':s['native_id']='ffffffff-1234-4123-a123-123456789012'
 if case=='machine':s['machine_id']='foreign-machine'
 if case=='epoch':s['epoch']+=1
 if case=='operation':s['operation_id']='ffffffff-1234-4123-a123-123456789012'
 if case=='operation-suffix':s['operation_id']+=':x'
 if case=='operation-prefix':s['operation_id']='0'+s['operation_id']+':0'
 if os.environ.get('FAKE_OPERATION_ATTEMPT'):s['operation_id']+=':'+os.environ['FAKE_OPERATION_ATTEMPT']
 if case=='requested':s['requested_workspace']='/foreign'
 if case=='resolved':s['workspace']='/foreign/.local/hub-worktrees/'+'b'*64
 if case=='mode':s['managed']=False
 if case=='project':s['project_id']='foreign/project'
 if case=='project-missing':s.pop('project_id')
 if case=='digest':s['workspace']=s['requested_workspace']+'/.local/hub-worktrees/'+'b'*64
 print(json.dumps({'session':s}));sys.exit(0)
if args[:2]==['intake','show']:
 print((root/'dispatch.json').read_text());sys.exit(0)
if args[:2]==['sessions','send']:
 body=sys.stdin.read();key=option('--key');effects=root/'effects.json';v=json.loads(effects.read_text()) if effects.exists() else {};v.setdefault(key,body);effects.write_text(json.dumps(v))
 if '--wait' not in args:print(json.dumps({'command_id':'queued-command'}));sys.exit(0)
 if os.environ.get('FAKE_SEND_FAIL')=='1':sys.exit(124)
 ack_latency=os.environ.get('FAKE_ACK_LATENCY')
 if ack_latency and float(option('--timeout'))<float(ack_latency):
  print('Command wait timed out; re-check status with the same key, do not blind-retry',file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_ACK')=='hub2':print(json.dumps({'command_wait':{'state':'acked','ack':{'delivery':'native_acknowledged'}}}));sys.exit(0)
 if os.environ.get('FAKE_ACK')=='held':print(json.dumps({'command_wait':{'state':'acked','ack':{'delivery':'composer_held'}}}));sys.exit(0)
 if os.environ.get('FAKE_ACK')=='failed':print(json.dumps({'command_wait':{'state':'failed','ack':{'error':'native_input_queued'}}}));sys.exit(0)
 print(json.dumps({'command_wait':{'state':'acked','ack':{'outcome':'delivered'}}}));sys.exit(0)
if args[:2]==['sessions','capture']:
 if os.environ.get('FAKE_ACK')=='hub2':print(json.dumps({'command_wait':{'state':'acked','ack':{'output':(root/'screen.txt').read_text(),'capture':(root/'screen.txt').read_text()}}}));sys.exit(0)
 print(json.dumps({'command_wait':{'state':'acked','ack':{'outcome':'delivered','capture':(root/'screen.txt').read_text()}}}));sys.exit(0)
if args[:2]==['sessions','stop']:
 stop_key=option('--key') if '--key' in args else ''
 unconfirmed_path=root/'stop-unconfirmed-keys.json'
 unconfirmed_keys=json.loads(unconfirmed_path.read_text()) if unconfirmed_path.exists() else []
 if os.environ.get('FAKE_STOP_REPLAY_UNCONFIRMED')=='1' and stop_key in unconfirmed_keys:
  # Hub replays a previously recorded unconfirmed STOP command by request_key
  # before evaluating whether the session is now terminal.
  print('stop_pending; command replayed; stop not yet confirmed',file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_STOP_RECORD_UNCONFIRMED')=='1':
  if stop_key not in unconfirmed_keys:unconfirmed_keys.append(stop_key);unconfirmed_path.write_text(json.dumps(unconfirmed_keys))
  print('stop_pending; command recorded; stop not yet confirmed',file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_STOP_FAIL')=='1':sys.exit(1)
 if 'FAKE_STOP_ERROR' in os.environ:print('Session HTTP request failed with status '+os.environ['FAKE_STOP_ERROR'],file=sys.stderr);sys.exit(1)
 if os.environ.get('FAKE_STOP_REFUSED')=='1':print('Session HTTP request failed with status 409 (session_not_running) (reconcile with --key '+stop_key+' via show/commands)',file=sys.stderr);sys.exit(1)
 if '--reason' not in args or not option('--reason').strip():sys.exit(1) # Hub2 409 stop_reason_required for a recently active session
 s=load();s['state']='stopped';s['stop_confirmed']=True;stopped=s
 if os.environ.get('FAKE_DISPATCH_RESTART')=='1':
  # Hub's dispatcher superseded the stopped session before the replacement start.
  ended=root/'ended.json';previous=json.loads(ended.read_text()) if ended.exists() else {}
  previous[s['id']]=s;ended.write_text(json.dumps(previous))
  d=json.loads((root/'dispatch.json').read_text())
  s={**s,'id':'e7b2cde4-7534-6a15-b2c9-8e21a4b7f901','operation_id':'3fbd665d-72ed-62a7-be96-9c30b9b6c249:0','native_id':'87654321-4321-4321-a321-210987654321','state':'running','stop_confirmed':False}
  d['intake']['session_id']=s['id'];d['intake']['dispatch'].update(id=s['id'],attempt_operation_id=s['operation_id'],native_id=s['native_id'])
  (root/'dispatch.json').write_text(json.dumps(d))
 save(s);print(json.dumps({'stop_wait':stopped}));sys.exit(0)
sys.exit(99)
'''
class ManagedOps(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory(prefix='ops-managed-',dir=FIXTURE_PARENT);self.addCleanup(self.temp.cleanup)
  self.home=pathlib.Path(self.temp.name);self.home.chmod(0o700);self.bin=self.home/'bin';self.bin.mkdir(mode=0o700);self.fake=self.home/'fake';self.fake.mkdir(mode=0o700)
  (self.fake/'legacy.json').write_text('[]');(self.fake/'screen.txt').write_text('normal ready prompt')
  for name in ('a','hub','git','gh','systemctl','systemd-run'):
   p=self.bin/name;p.write_text(FAKE);p.chmod(0o700)
  for name,source in [('oncall-send',REPO/'ops/lib/send.sh'),('orch-send',REPO/'ops/lib/send.sh'),('session-ctl.sh',CTL)]:
   # Installed wrappers are executable copies; tracked send.sh is100644.
   target=self.bin/name;target.write_bytes(source.read_bytes());target.chmod(0o700)
  skills=self.home/'skills';(skills/'.git').mkdir(parents=True);(skills/'.agents/skills').mkdir(parents=True)
  self.env={'PATH':str(self.bin)+':/usr/bin:/bin','HOME':str(self.home),'TMPDIR':str(self.home),'FAKE':str(self.fake),'BASE_REPO':str(self.home/'base'),'SKILLS_REPO':str(skills),'SKILLS_DIR':str(skills/'.agents/skills'),'OPS_LOCK_DIR':str(self.home),'OPS_TIMERS':'0','OPS_HUB_REPORT':'0','OPS_HUB_MACHINE':'fixture-machine','MIN_RESTART_GAP':'0','PYTHONDONTWRITEBYTECODE':'1','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_ALLOW_PROTOCOL':'file','GIT_TERMINAL_PROMPT':'0'}
 def invoke(self,argv,*,success=True,extra=None):
  child=None
  try:
   child=subprocess.Popen(argv,env={**self.env,**(extra or {})},stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
   stdout,stderr=child.communicate(timeout=12)
   if success:self.assertEqual(child.returncode,0,(stdout+stderr).decode())
   else:self.assertNotEqual(child.returncode,0,(stdout+stderr).decode())
   return (stdout+stderr).decode()
  finally:
   if child is not None and child.poll() is None:
    os.killpg(child.pid,signal.SIGKILL);child.wait(timeout=3)
 def ctl(self,command='start',role='oncall',**kwargs):return self.invoke(['bash',str(CTL),role,command],**kwargs)
 def calls(self,name='hub'):
  p=self.fake/(name+'.jsonl');return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
 def count(self,kind):return sum(a[:2]==['sessions',kind] for a in self.calls())
 def state(self,role='oncall'):return self.home/'tmp/agent-reports'/role/'state'
 def record(self,role='oncall'):return json.loads((self.state(role)/'managed/current.json').read_text())
 def assert_no_native_mutations(self):
  self.assertFalse(any(a[0] in ('start','send','kill','forget','engines') for a in self.calls('a')))
 def start_args(self):return next(a for a in self.calls() if a[:2]==['sessions','start'])
 def opt(self,argv,flag):return argv[argv.index(flag)+1]
 def test_pinned_go_muse_exact_cwd_interactive_binding_and_useful_brief(self):
  # intake ee09a602: the general picker pool placed oncall on claude/opus and
  # Hub nested a worktree under ops/oncall; the start now pins both.
  self.ctl();r=self.record();self.assertTrue(r['brief_sent']);self.assertEqual(r['binding']['machine'],'fixture-machine')
  self.assertEqual(r['binding']['resolved'],r['requested']);self.assertTrue(r['requested'].endswith('/git/agent-hub-wt-oncall-run/ops/oncall'))
  start=self.start_args()
  for banned in ('--workspace','--profile','--force','--with-goal','--headless','--intake-worktree','--effort'):self.assertNotIn(banned,start)
  self.assertEqual(self.opt(start,'--cwd'),r['requested'])
  self.assertEqual((self.opt(start,'--engine'),self.opt(start,'--model')),('go','opencode-go/muse-ember-1.1'))
  self.assertIn('go-muse',self.opt(start,'--reason'));self.assertEqual(r['route']['policy'],'go-muse')
  self.assertEqual(self.opt(start,'--intake-task-id'),'99204fc9-818d-4c2c-8613-4d02d0caa674')
  self.assertIn('--interactive',start);self.assertIn('--intake-task-id',start)
  bodies=json.loads((self.fake/'effects.json').read_text());self.assertIn('Run the oncall check now:',next(iter(bodies.values())));self.assertNotIn('/loop',next(iter(bodies.values())))
  self.assertEqual((self.state()/'managed/current.json').stat().st_mode&0o777,0o600);self.assert_no_native_mutations()
 def test_route_falls_back_by_hub_quota_and_never_claude_argon_astra_or_high(self):
  pools=lambda go,gem,zai:json.dumps({'pools':[{'provider':'go','harness':['opencode'],'state':'fresh','remaining_percent':go,'limit_reached':go==0},
   {'provider':'gemini','harness':['antigravity'],'state':'fresh','remaining_percent':gem,'limit_reached':gem==0},
   {'provider':'zai','harness':['zcodex'],'state':'fresh','remaining_percent':zai,'limit_reached':zai==0},
   {'provider':'anthropic','harness':['claude'],'state':'fresh','remaining_percent':90,'limit_reached':False}]})
  for quota,engine,model,effort in ((pools(50,50,50),'go','opencode-go/muse-ember-1.1',None),
                                    (pools(0,50,50),'antigravity','gemini-4-hydrogen-medium','medium'),
                                    (pools(0,0,50),'zcodex','glm-5.3-flash','medium')):
   with self.subTest(engine=engine):
    shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
    self.ctl(extra={'FAKE_QUOTA':quota});start=self.start_args()
    self.assertEqual((self.opt(start,'--engine'),self.opt(start,'--model')),(engine,model))
    self.assertEqual(self.opt(start,'--effort') if '--effort' in start else None,effort)
    joined=' '.join(self.opt(start,f) for f in ('--engine','--model','--reason')+(('--effort',) if '--effort' in start else ())).lower()
    for bad in ('claude','opus','argon','astra','high','max'):self.assertNotIn(bad,joined.replace(' (non-claude, non-astra, no high effort)',''))
  # Claude preference is overridden; no allowlisted quota holds the start without any submission.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  out=self.ctl(success=False,extra={'FAKE_QUOTA':pools(0,0,0),'ONCALL_ENGINE':'claude'})
  self.assertIn('a new start is held',out);self.assertEqual(self.count('start'),0);self.assertFalse(self.record()['submitted'])
  self.ctl(extra={'FAKE_QUOTA':pools(50,0,0),'ONCALL_ENGINE':'claude'});self.assertEqual(self.opt(self.start_args(),'--engine'),'go');self.assertEqual(self.count('start'),1)
  self.assert_no_native_mutations()
 def test_watchdog_pending_hub_start_is_not_a_failure(self):
  self.ctl();p=self.fake/'session.json';s=json.loads(p.read_text());s['state']='pending';s['dispatch_state']='native_bound';p.write_text(json.dumps(s))
  out=self.ctl('check');self.assertIn('managed start pending in Hub',out);self.assertNotIn('recovery FAILED',out)
  self.assertFalse((self.home/'tmp/agent-reports/oncall/inbox').exists() and any(x.name.startswith('watchdog-') for x in (self.home/'tmp/agent-reports/oncall/inbox').iterdir()))
  (self.state()/'last_start').write_text(str(int(time.time())-7200))
  out=self.ctl('check',success=False);self.assertIn('still pending after',out);self.assertEqual(self.count('start'),1)
 def test_watchdog_publishes_open_intake_snapshot_for_oncall_dedup(self):
  self.ctl();self.ctl('check',extra={'FAKE_INTAKES':'1'})
  snap=self.state()/'open-intakes.json';doc=json.loads(snap.read_text());self.assertEqual(snap.stat().st_mode&0o777,0o600)
  self.assertEqual({x['status'] for x in doc['items']},{'open','queued','running','needs_attention','failed','completed-awaiting-review'})
  self.assertNotIn('text',doc['items'][0]);self.assertEqual(doc['items'][0]['project'],'alexeygrigorev/agent-hub')
  snap.unlink();out=self.ctl('check');self.assertIn('open-intake snapshot skipped',out);self.assertFalse(snap.exists())
  self.assertEqual([x.name for x in self.state().iterdir() if x.name.startswith('.open-intakes')],[])
 def test_lost_start_response_reconciles_original_id_without_duplicate(self):
  self.ctl(extra={'FAKE_START_LOST':'1'});r=self.record();self.ctl();self.assertEqual(self.count('start'),1);self.assertEqual(self.record()['key'],r['key']);self.assert_no_native_mutations()
 def test_unknown_start_and_reconcile_only_never_resubmit(self):
  self.ctl(success=False,extra={'FAKE_SHOW_FAIL':'1'});key=self.record()['key'];self.assertEqual(self.count('start'),1)
  self.ctl('reconcile-only',success=False,extra={'FAKE_SHOW_FAIL':'1'});self.ctl('reconcile-only');self.assertEqual(self.count('start'),1);self.assertEqual(self.count('send'),0)
  self.ctl();self.assertEqual(self.count('start'),1);self.assertEqual(self.record()['key'],key);self.assertEqual(self.count('send'),1)
 def test_watchdog_resumes_original_brief_after_binding_loss_without_new_start(self):
  self.ctl(success=False,extra={'FAKE_SHOW_FAIL':'1'});self.assertFalse(self.record()['brief_sent'])
  self.ctl('check');self.assertEqual(self.count('start'),1);self.assertEqual(self.count('send'),1);self.assertTrue(self.record()['brief_sent'])
 def test_watchdog_replays_missing_replacement_after_native_deadline(self):
  self.ctl()
  old=self.record()
  session_path=self.fake/'session.json'
  ended=json.loads(session_path.read_text())
  ended.update(state='failed',reason='native_deadline_exceeded')
  session_path.write_text(json.dumps(ended))
  dispatch_path=self.fake/'dispatch.json'
  task={'id':old['intake'],'project':old['project'],'status':'failed','session_id':old['id'],
        'dispatch':{'id':old['id'],'state':'failed'}}
  dispatch_path.write_text(json.dumps({'intake':task}))

  # A single watchdog tick retires the terminal session and retries the same
  # replacement request after the first POST failed before creating a session.
  out=self.ctl('check',extra={'FAKE_STOP_REFUSED':'1','FAKE_START_REJECT_ONCE':'1','FAKE_ACK':'hub2'})
  self.assertIn('owned terminal Hub session',out)
  replacement=self.record()
  self.assertNotEqual(replacement['key'],old['key'])
  self.assertTrue(replacement['submitted'])
  out=self.ctl('check')
  self.assertIn('OK session=',out)
  starts=[a for a in self.calls() if a[:2]==['sessions','start']]
  self.assertEqual(len(starts),3)
  self.assertEqual(starts[1],starts[2])
  running=self.record()
  self.assertEqual(running['id'],replacement['id'])
  self.assertTrue(running['brief_sent'])
  self.assertEqual(running['assignment']['epoch'],running['binding']['epoch'])
  self.assertEqual(self.count('stop'),1)
  self.assert_no_native_mutations()
 def test_watchdog_resumes_existing_missing_request_after_outage(self):
  self.ctl(success=False,extra={'FAKE_START_REJECT':'1'})
  old=self.record()
  (self.fake/'session.json').write_text(json.dumps({'id':'unrelated'}))
  (self.fake/'dispatch.json').write_text(json.dumps({'intake':{
   'id':old['intake'],'project':old['project'],'status':'open','session_id':None,'dispatch':None}}))
  self.ctl('reconcile-only',success=False)
  self.assertEqual(self.count('start'),1)
  self.assertIn('OK session=',self.ctl('check'))
  starts=[a for a in self.calls() if a[:2]==['sessions','start']]
  self.assertEqual(starts,[starts[0],starts[0]])
  self.assertEqual(self.record()['id'],old['id'])
  self.assertTrue(self.record()['brief_sent'])
 def test_oncall_kickoff_waits_for_a_slow_native_ack(self):
  self.ctl(success=False,extra={'FAKE_SHOW_FAIL':'1'})
  self.ctl('reconcile-only')
  row=self.record();self.assertFalse(row['brief_sent'])
  (self.state()/'restart_failures').write_text('1\n')
  out=self.ctl('check',extra={'FAKE_ACK_LATENCY':'42','FAKE_ACK':'hub2'})
  self.assertIn('OK session=',out)
  self.assertEqual((self.state()/'restart_failures').read_text(),'0\n')
  self.assertFalse(any((self.home/'tmp/agent-reports/oncall/inbox').glob('watchdog-*.md')))
  confirmed=self.record();self.assertTrue(confirmed['brief_sent']);self.assertEqual(confirmed['id'],row['id'])
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0)
  send=next(a for a in self.calls() if a[:2]==['sessions','send'])
  self.assertEqual(self.opt(send,'--key'),row['key']+'-brief')
  self.assert_no_native_mutations()
 def test_oncall_start_waits_for_public_pending_through_first_activity(self):
  self.ctl(extra={'FAKE_PUBLIC_STARTUP':'1'})
  self.assertTrue(self.record()['brief_sent'])
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('send'),1)
  self.assert_no_native_mutations()
 def test_oncall_start_waits_for_claimed_hub_session(self):
  self.ctl(extra={'FAKE_FIRST_SHOW_CLAIMED':'1'})
  self.assertTrue(self.record()['brief_sent'])
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('send'),1)
  self.assert_no_native_mutations()
 def missing_start_with_live_dispatch(self,interactive=True):
  self.ctl(success=False,extra={'FAKE_START_REJECT':'1'})
  old=self.record()
  digest=__import__('hashlib').sha256(json.dumps(
      {'intake_id':old['intake'],'project_id':old['project']},sort_keys=True).encode()).hexdigest()
  live=dict(id='d6a1bdc3-6423-594f-afc7-3f8799d43c68',
            operation_id='2eac554c-61dc-51f6-add5-5b8a9f5a0138:0',
            native_id='12345678-1234-4123-a123-123456789012',
            project_id=old['project'],intake_id=old['intake'],machine_id=old['target_machine'],
            requested_workspace=old['requested'],workspace=old['requested']+'/.local/hub-worktrees/'+digest,
            epoch=8,state='running',managed=True,interactive=interactive)
  dispatch=dict(id=live['id'],attempt_operation_id=live['operation_id'],state='running',
                machine_id=live['machine_id'],epoch=live['epoch'],native_id=live['native_id'])
  (self.fake/'session.json').write_text(json.dumps(live))
  (self.fake/'dispatch.json').write_text(json.dumps({'intake':{
     'id':old['intake'],'project':old['project'],'session_id':live['id'],'dispatch':dispatch}}))
  return old,live
 def test_watchdog_and_reconcile_only_rebind_missing_start(self):
  for command in ('check','reconcile-only'):
   with self.subTest(command=command):
    shutil.rmtree(self.home/'tmp',ignore_errors=True)
    for path in self.fake.glob('*.jsonl'):path.unlink()
    (self.fake/'session.json').unlink(missing_ok=True)
    (self.fake/'dispatch.json').unlink(missing_ok=True)
    old,live=self.missing_start_with_live_dispatch()
    inbox=self.home/'tmp/agent-reports/oncall/inbox'
    pending=inbox/'pending.md';pending.write_text('durable alert')
    stale=time.time()-1300;os.utime(pending,(stale,stale));(self.state()/'last_start').write_text(str(int(stale)))
    output=self.ctl(command,extra={'FAKE_ACK':'hub2'})
    self.assertIn(f"rebound missing managed oncall request {old['id']} to {live['id']}",output)
    row=self.record();self.assertEqual(row['id'],old['id']);self.assertEqual(row['rebound']['id'],live['id'])
    self.assertEqual(self.count('send'),int(command=='check'))
    result=self.invoke([str(self.bin/'oncall-send'),'deliver after rebind'],extra={'FAKE_ACK':'hub2'})
    self.assertIn('DELIVERY=delivered',result)
    self.assertTrue(pending.exists())
    sends=[a for a in self.calls() if a[:2]==['sessions','send']]
    self.assertTrue(all(a[2]==live['id'] and '--wait' in a for a in sends))
    self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0);self.assert_no_native_mutations()
 def test_start_refused_intake_already_assigned_binds_to_headless_dispatch(self):
  # Intake bdc67836: Hub's dispatcher ran the standing intake as a headless task
  # session and refused the watchdog's replacement start with 409; rebind then
  # refused the non-interactive session and paged every tick while it ran.
  _,live=self.missing_start_with_live_dispatch(interactive=False)
  shutil.rmtree(self.state()/'managed')
  for path in self.fake.glob('*.jsonl'):path.unlink()
  out=self.ctl('start',extra={'FAKE_START_ASSIGNED':'1'})
  self.assertIn('Session HTTP request failed with status 409 (intake_already_assigned)',out)
  self.assertIn('intake_already_assigned: the dispatcher owns the oncall session; binding to its live dispatch',out)
  row=self.record()
  self.assertIn(f"rebound missing managed oncall request {row['id']} to {live['id']}",out)
  self.assertIn(f"dispatch session {live['id']} read by this credential: state=running operation={live['operation_id']} native={live['native_id']} interactive=False",out)
  self.assertEqual((row['rebound']['id'],row['rebound']['operation'],row['rebound']['binding']['native']),
                   (live['id'],live['operation_id'],live['native_id']))
  # Hub refuses send to a headless session (409 headless_send_refused).
  self.assertTrue(row['brief_sent']);self.assertEqual(self.count('send'),0)
  # The watchdog reports the bound session by its native id.
  for _ in range(3):
   tick=self.ctl('check')
   self.assertIn(f"OK session={live['native_id']}",tick);self.assertNotIn('recovery FAILED',tick)
  self.assertEqual((self.state()/'restart_failures').read_text(),'0\n')
  self.assertFalse(any((self.home/'tmp/agent-reports/oncall/inbox').glob('watchdog-*.md')))
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0)
  self.assert_no_native_mutations()
  # Planned pre-deadline rotation of a dispatcher-started session: the owned STOP
  # lands, the replacement start is refused the same way and binds to the successor.
  # Rotation uses the rebound timestamp. Fast runners can finish all checks in one second.
  aged=self.record()
  aged['rebound']['at']=int(time.time())-120
  (self.state()/'managed/current.json').write_text(json.dumps(aged))
  rotation=self.ctl('check',extra={'MAX_SESSION_AGE':'60','FAKE_START_ASSIGNED':'1','FAKE_DISPATCH_RESTART':'1'})
  self.assertIn(f"ROTATE session={live['native_id']}: age",rotation)
  self.assertIn('intake_already_assigned: the dispatcher owns the oncall session; binding to its live dispatch',rotation)
  self.assertIn('rotated session=87654321-4321-4321-a321-210987654321',rotation)
  self.assertNotIn('recovery FAILED',rotation)
  self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),2)
  self.assertEqual(self.record()['rebound']['id'],'e7b2cde4-7534-6a15-b2c9-8e21a4b7f901')
  self.assertIn('OK session=87654321-4321-4321-a321-210987654321',self.ctl('check'))
 def test_rebind_refusal_names_the_failed_check(self):
  # The watchdog journal must tell an invisible dispatch session (credential
  # scope) from one that does not match the intake dispatch.
  old,live=self.missing_start_with_live_dispatch()
  hidden=self.ctl('reconcile-only',success=False,extra={'FAKE_SHOW_HIDDEN':'1'})
  self.assertIn(f'managed refusal: dispatch session {live["id"]} is not visible to this credential',hidden)
  self.assertEqual(self.record(),old)
  foreign=self.ctl('reconcile-only',success=False,extra={'FAKE_FOREIGN':'epoch'})
  self.assertIn(f'managed refusal: dispatch session {live["id"]} does not match the intake dispatch',foreign)
  self.assertEqual(self.record(),old)
  self.assertEqual(self.count('send'),0);self.assertEqual(self.count('stop'),0)
 def test_rebind_accepts_bare_not_found_variant(self):
  # Intake 120ee511: Hub's 404 code wording may vary (route_not_found live,
  # bare not_found possible); every *not_found variant must rebind.
  for code in ('route_not_found','session_not_found','not_found'):
   with self.subTest(code=code):
    import shutil as _shutil
    _shutil.rmtree(self.home/'tmp',ignore_errors=True)
    for path in self.fake.glob('*.jsonl'):path.unlink()
    (self.fake/'session.json').unlink(missing_ok=True)
    (self.fake/'dispatch.json').unlink(missing_ok=True)
    old,live=self.missing_start_with_live_dispatch()
    out=self.ctl('check',extra={'FAKE_ACK':'hub2','FAKE_404_CODE':code})
    self.assertIn(f"rebound missing managed oncall request {old['id']} to {live['id']}",out)
    row=self.record();self.assertEqual(row['rebound']['id'],live['id'])
 def test_missing_start_refuses_foreign_dispatch_and_transport_failure(self):
  old,_=self.missing_start_with_live_dispatch()
  self.ctl('reconcile-only',success=False,extra={'FAKE_SHOW_FAIL':'1'})
  self.assertFalse(any(a[:2]==['intake','show'] for a in self.calls()))
  for field in ('intake','machine','epoch','operation','requested','mode'):
   with self.subTest(field=field):
    self.ctl('reconcile-only',success=False,extra={'FAKE_FOREIGN':field})
    self.assertEqual(self.record(),old)
  self.assertEqual(self.count('send'),0);self.assertEqual(self.count('stop'),0)
 def test_lost_brief_ack_reuses_exact_send_key_and_effect(self):
  self.ctl(success=False,extra={'FAKE_SEND_FAIL':'1'});self.ctl();self.assertEqual(self.count('start'),1)
  sends=[a for a in self.calls() if a[:2]==['sessions','send']];self.assertEqual(len(sends),2);self.assertEqual(sends[0],sends[1]);self.assertEqual(len(json.loads((self.fake/'effects.json').read_text())),1)
 def test_poller_saves_and_queues_distinct_alerts_without_native_ack(self):
  self.ctl()
  for i in range(10):
   body=f'Fixture alert {i}'
   result=subprocess.run([str(self.bin/'oncall-send')],input=body,text=True,capture_output=True,
                         env={**self.env,'OPS_INBOX_QUEUE_ONLY':'1','FAKE_SEND_FAIL':'1'},timeout=10)
   self.assertEqual(result.returncode,2,result.stdout+result.stderr)
   self.assertIn('DELIVERY=queued',result.stdout)
   saved=pathlib.Path(next(line for line in result.stdout.splitlines() if line.startswith('INBOX=saved '))[12:])
   self.assertIn(body,saved.read_text())
  sends=[args for args in self.calls() if args[:2]==['sessions','send']]
  self.assertIn('--wait',sends[0]) # startup still requires a native acknowledgement
  self.assertEqual(len(sends),11)
  self.assertTrue(all('--wait' not in args for args in sends[1:]))
  self.assertEqual(len({self.opt(args,'--key') for args in sends}),11)
  self.assert_no_native_mutations()
 def test_hub2_attempt_operation_id_binds_and_delivers_brief(self):
  # 8 Dec 2026 (dapier intake 695e560a): Hub2 returned operation_id '<operation>:0' for a
  # running managed on-call session, the exact match refused it and every watchdog run failed.
  self.ctl(success=False,extra={'FAKE_OPERATION_ATTEMPT':'0','FAKE_ACK':'held'});self.assertFalse(self.record()['brief_sent'])
  live={'FAKE_OPERATION_ATTEMPT':'0','FAKE_ACK':'hub2'};self.ctl(extra=live);r=self.record();self.assertTrue(r['brief_sent']);self.assertIsNotNone(r['binding'])
  out=self.ctl('check',extra=live);self.assertIn('OK session=',out);self.ctl('reconcile-only',extra={'FAKE_OPERATION_ATTEMPT':'12'})
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('send'),2);self.assertGreaterEqual(self.count('capture'),1);self.assert_no_native_mutations()
 def test_all_foreign_binding_fields_hold_without_send_stop_or_new_start(self):
  self.ctl();initial=(self.count('start'),self.count('send'),self.count('stop'))
  for field in ('intake','native','machine','epoch','operation','operation-suffix','operation-prefix','requested','resolved','mode','project','project-missing','digest'):
   with self.subTest(field=field):self.ctl('reconcile-only',success=False,extra={'FAKE_FOREIGN':field})
  self.assertEqual((self.count('start'),self.count('send'),self.count('stop')),initial)
 def test_foreign_prebinding_does_not_claim_or_deliver(self):
  self.ctl(success=False,extra={'FAKE_FOREIGN':'intake'});self.assertEqual(self.count('send'),0);self.assertIsNone(self.record()['binding']);self.assert_no_native_mutations()
 def test_unknown_stop_never_starts_replacement(self):
  self.ctl();old=self.record();self.ctl('restart',success=False,extra={'FAKE_STOP_FAIL':'1'});self.assertEqual(self.count('start'),1);self.assertFalse(self.record()['retired']);self.assertEqual(self.record()['key'],old['key'])
 def test_qualified_stop_then_one_new_generation_archives_old(self):
  self.ctl();old=self.record();self.ctl('restart');new=self.record();self.assertEqual(self.count('start'),2);self.assertEqual(self.count('stop'),1);self.assertNotEqual(old['key'],new['key'])
  history=self.state()/'managed'/(old['key']+'.retired.json');self.assertTrue(json.loads(history.read_text())['retired']);self.assert_no_native_mutations()
 def test_natural_exit_never_authorizes_restart_as_confirmed_stop(self):
  self.ctl();p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='failed',stop_confirmed=False);p.write_text(json.dumps(s))
  self.ctl('restart',success=False,extra={'FAKE_STOP_FAIL':'1'});self.assertEqual(self.count('start'),1);self.assertFalse(self.record()['retired'])
 def test_inbox_saved_and_delivered_via_exact_managed_hub_id(self):
  self.ctl();self.invoke([str(self.bin/'oncall-send'),'useful inbox item']);self.assertEqual(self.count('send'),2);self.assertEqual(len(list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))),1);self.assert_no_native_mutations()
 def test_unknown_flag_rejected_without_inbox_write(self):
  # Intake ca922d93 (landed as 4041ef8d): a routine probing `oncall-send
  # --help` saved the literal flag text as inbox noise. Unknown dash-leading
  # options are usage errors now and must never touch the inbox.
  self.ctl();inbox=self.home/'tmp/agent-reports/oncall/inbox'
  for flag in ('--help','--bogus','-h','-x'):
   with self.subTest(flag=flag):
    before=sorted(p.name for p in inbox.glob('*.md')) if inbox.exists() else []
    result=subprocess.run([str(self.bin/'oncall-send'),flag],capture_output=True,text=True,
                          env=self.env,timeout=10)
    self.assertEqual(result.returncode,64,result.stdout+result.stderr)
    self.assertIn('STATUS=error unknown option',result.stdout+result.stderr)
    after=sorted(p.name for p in inbox.glob('*.md')) if inbox.exists() else []
    self.assertEqual(before,after)
  # Only the managed start brief was sent; no inbox delivery was attempted.
  self.assertEqual(self.count('send'),1);self.assert_no_native_mutations()
 def test_dashdash_separator_saves_flag_like_body(self):
  # Explicit `--` escape hatch from 4041ef8d: dash-leading bodies still work.
  self.ctl()
  out=self.invoke([str(self.bin/'oncall-send'),'--','--help'])
  self.assertIn('DELIVERY=delivered',out)
  saved=list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))
  self.assertEqual(len(saved),1);self.assertIn('--help',saved[0].read_text())
 def test_file_body_saved_and_delivered(self):
  # --file is an explicit body source and keeps working exactly as before.
  self.ctl();src=self.home/'alert.txt';src.write_text('file body alert')
  out=self.invoke([str(self.bin/'oncall-send'),'--file',str(src)])
  self.assertIn('DELIVERY=delivered',out)
  saved=list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))
  self.assertEqual(len(saved),1);self.assertIn('file body alert',saved[0].read_text())
 def test_inbox_foreign_binding_retains_file_without_native_fallback(self):
  self.ctl();self.invoke([str(self.bin/'oncall-send'),'durable pending inbox'],success=False,extra={'FAKE_FOREIGN':'native'});self.assertEqual(self.count('send'),1);self.assertEqual(len(list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))),1);self.assert_no_native_mutations()
 def test_managed_malformed_or_symlink_state_never_native_fallback(self):
  self.ctl();p=self.state()/'managed/current.json';p.write_text('{}');self.invoke([str(self.bin/'oncall-send'),'still safe'],success=False);self.assert_no_native_mutations()
 def test_recent_inbox_healthy_and_stale_inbox_requires_qualified_recovery(self):
  self.ctl();f=self.home/'tmp/agent-reports/oncall/inbox/item.md';f.write_text('pending');self.ctl('check');self.assertEqual(self.count('start'),1)
  old=time.time()-1300;os.utime(f,(old,old));(self.state()/'last_start').write_text(str(int(old)))
  self.ctl('check');self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),2);self.assert_no_native_mutations()
 def test_permission_menu_never_receives_automatic_keystrokes(self):
  (self.fake/'screen.txt').write_text('Do you trust this folder? Yes, proceed');self.ctl();self.assert_no_native_mutations();self.assertFalse(any('--hex' in x for a in self.calls() for x in a))
 def test_managed_usage_limit_both_roles_stops_and_replaces_through_hub(self):
  for role in ('oncall','orchestrator'):
   self.ctl(role=role);(self.fake/'screen.txt').write_text('You have hit your weekly limit')
   before=self.count('start');self.ctl('check',role=role);self.assertEqual(self.count('start'),before+1)
   (self.fake/'screen.txt').write_text('normal ready prompt')
  self.assert_no_native_mutations()
 def test_orchestrator_proof_and_tick_deadlines_retained(self):
  self.ctl(role='orchestrator');state=self.state('orchestrator');state.joinpath('last_start').write_text(str(int(time.time())-2000))
  self.ctl('check',role='orchestrator');self.assertTrue((state/'proof_due').exists());due,path,engine=(state/'proof_due').read_text().split();self.assertEqual(engine,'hub')
  ticks=self.home/'tmp/agent-reports/orchestrator-ticks.jsonl';ticks.write_text(json.dumps({'ts':datetime.datetime.now(datetime.timezone.utc).isoformat()})+'\n')
  self.ctl('check',role='orchestrator');self.assertFalse((state/'proof_due').exists())
 def test_live_unmanaged_role_read_only_until_owner_handoff(self):
  ws=self.home/'git/agent-hub-wt-oncall-run/ops/oncall';ws.mkdir(parents=True)
  (self.fake/'legacy.json').write_text(json.dumps([{'id':'legacy-oncall','workspace':str(ws),'tag':'oncall-engineer','phase':'running','worker_alive':True}]))
  self.ctl();self.assertEqual(self.count('start'),0)
  self.ctl('restart',success=False);self.assertEqual(self.count('stop'),0);self.assert_no_native_mutations()
 def zombie_fixture(self,workload_pid):
  # A worker whose cmdline is exactly `aplexer worker --id <id>` and that
  # ignores SIGTERM, like the stuck worker 3997618 on 29 Nov 2026.
  scripts=self.home/'zombie-worker';scripts.mkdir()
  (scripts/'worker').write_text("trap '' TERM\nwhile :; do sleep 1; done\n")
  worker=subprocess.Popen(['bash','-c','exec -a aplexer bash worker --id zombie-oncall'],cwd=scripts,start_new_session=True)
  def cleanup():
   if worker.poll() is None:worker.kill()
   worker.wait(timeout=5)
  self.addCleanup(cleanup)
  for _ in range(50):
   try:
    if open('/proc/%d/cmdline'%worker.pid,'rb').read().split(b'\0')[:4]==[b'aplexer',b'worker',b'--id',b'zombie-oncall']:break
   except OSError:pass
   time.sleep(0.1)
  ws=self.home/'git/agent-hub-wt-oncall-run/ops/oncall'
  (self.fake/'legacy.json').write_text(json.dumps([{'id':'zombie-oncall','workspace':str(ws),'tag':'oncall-engineer','phase':'running',
   'worker_alive':True,'worker_pid':worker.pid,'workload_pid':workload_pid}]))
  return worker
 def test_zombie_worker_with_exited_workload_is_reaped_and_oncall_restarted(self):
  exited=subprocess.Popen(['true']);exited.wait()
  worker=self.zombie_fixture(exited.pid)
  self.assertFalse((self.home/'git/agent-hub-wt-oncall-run').exists())  # the worktree was missing too
  out=self.ctl('check',extra={'FAKE_KILL_NOOP':'1','FAKE_FORGET_OK':'1','ZOMBIE_KILL_GRACE':'1'})
  self.assertEqual(worker.wait(timeout=10),-signal.SIGKILL,out)
  self.assertIn(['kill','zombie-oncall'],self.calls('a'));self.assertIn(['forget','zombie-oncall','--force'],self.calls('a'))
  self.assertIn('reaped zombie session zombie-oncall',out)
  self.assertTrue((self.home/'git/agent-hub-wt-oncall-run/.git').exists(),out)
  self.assertIn('recreated missing run worktree',out)
  self.assertTrue(any(c[2:4]==['worktree','prune'] for c in self.calls('git')),self.calls('git'))
  self.assertEqual(self.count('start'),1,out);self.assertTrue(self.record()['brief_sent'])
 def test_worker_with_live_workload_is_never_reaped(self):
  worker=self.zombie_fixture(os.getpid())
  self.ctl('check',extra={'FAKE_KILL_NOOP':'1','FAKE_FORGET_OK':'1','ZOMBIE_KILL_GRACE':'1'})
  self.ctl('restart',success=False,extra={'FAKE_KILL_NOOP':'1','FAKE_FORGET_OK':'1','ZOMBIE_KILL_GRACE':'1'})
  self.assertIsNone(worker.poll());self.assertEqual(self.count('start'),0);self.assert_no_native_mutations()
 def test_unverified_legacy_record_still_blocks_replacement(self):
  ws=self.home/'git/agent-hub-wt-oncall-run/ops/oncall'
  (self.fake/'legacy.json').write_text(json.dumps([{'id':'starting-oncall','workspace':str(ws),'tag':'oncall-engineer','phase':'starting','worker_alive':True,'worker_pid':os.getpid(),'workload_pid':None}]))
  out=self.ctl('restart',success=False,extra={'FAKE_KILL_NOOP':'1','FAKE_FORGET_OK':'1'})
  self.assertIn('acknowledged owner retirement',out);self.assertEqual(self.count('start'),0)
  self.assertFalse(any(c[0] in ('kill','forget') for c in self.calls('a')))
 def test_local_engine_overrides_cannot_pin_new_managed_route(self):
  self.ctl(extra={'ENGINE':'claude','ENGINE_SELECTED':'1','ONCALL_ENGINE':'opencode'});start=self.start_args();self.assertEqual(self.opt(start,'--engine'),'go');self.assertNotIn('claude',self.opt(start,'--model'));self.assert_no_native_mutations()
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  self.ctl(role='orchestrator',extra={'ENGINE':'claude','ORCH_FALLBACK_ENGINE':'claude'});self.assertEqual(self.opt(self.start_args(),'--engine'),'antigravity')
 def test_default_machine_is_explicit_not_fleet_guess(self):
  env=self.env.pop('OPS_HUB_MACHINE');self.addCleanup(lambda:self.env.update(OPS_HUB_MACHINE=env));self.ctl();self.assertEqual(self.record()['target_machine'],'hetzner-aplexer')
 def test_skills_sync_retains_actual_owned_file_git_fast_forward(self):
  # Same file-only Git behavior exercised by the original suite, retained
  # without any remote network or provider access.
  realgit='/usr/bin/git';origin=self.home/'origin.git';base=self.home/'base';push=self.home/'pusher';rundir=self.home/'git/agent-hub-wt-oncall-run'
  def git(*args):
   return self.invoke([realgit,*map(str,args)]).strip()
  git('init','-q','--bare','-b','main',origin);git('clone','-q',origin,base)
  git('-C',base,'-c','user.name=t','-c','user.email=t@example.invalid','commit','-q','--allow-empty','-m','one')
  git('-C',base,'push','-q','origin','HEAD:main');git('-C',base,'fetch','-q','origin');git('-C',base,'worktree','add','-q','--detach',rundir,'origin/main')
  old=git('-C',rundir,'rev-parse','HEAD');git('clone','-q',origin,push)
  git('-C',push,'-c','user.name=t','-c','user.email=t@example.invalid','commit','-q','--allow-empty','-m','two')
  git('-C',push,'push','-q','origin','HEAD:main');new=git('-C',push,'rev-parse','HEAD')
  output=self.ctl('skills-sync',extra={'PATH':'/usr/bin:'+str(self.bin)+':/bin'})
  self.assertNotEqual(old,new);self.assertEqual(git('-C',rundir,'rev-parse','HEAD'),new);self.assertIn('run checkout updated',output);self.assertIn('skills synced',output)
 def test_legacy_nested_inbox_delivery_is_explicit_until_adopted(self):
  ws=self.home/'git/agent-hub-wt-oncall-run/ops/oncall/.local/hub-worktrees/legacy'
  (self.fake/'legacy.json').write_text(json.dumps([{'id':'legacy-oncall','workspace':str(ws),'tag':'oncall-engineer','phase':'running','worker_alive':True}]))
  output=self.invoke([str(self.bin/'oncall-send'),'nested inbox item'])
  self.assertIn('DELIVERY=delivered',output);self.assertEqual(self.count('start'),0)
  sends=[a for a in self.calls('a') if a[0]=='send'];self.assertEqual(len(sends),1);self.assertEqual(sends[0][1],'legacy-oncall')
 def test_hub_rejection_does_not_enter_local_quota_or_native_fallback(self):
  self.ctl(success=False,extra={'FAKE_START_REJECT':'1'});self.assertEqual(self.count('start'),1)
  self.ctl('reconcile-only',success=False);self.assertEqual(self.count('start'),1);self.assert_no_native_mutations()
 def test_first_binding_requires_exact_public_project(self):
  for field in ('project-missing','project'):
   with self.subTest(field=field):
    self.ctl(success=False,extra={'FAKE_FOREIGN':field})
    self.assertIsNone(self.record()['binding']);self.assertEqual(self.count('send'),0)
  self.assertEqual(self.count('start'),1);self.assert_no_native_mutations()
 def test_first_binding_rejects_wrong_actual_intake_digest(self):
  self.ctl(success=False,extra={'FAKE_FOREIGN':'digest'})
  self.assertIsNone(self.record()['binding']);self.assertEqual(self.count('send'),0);self.assert_no_native_mutations()
 def test_nested_hub_worktree_from_older_hub_is_still_valid(self):
  self.ctl(extra={'FAKE_WORKSPACE_MODE':'nested'});r=self.record()
  self.assertNotEqual(r['binding']['resolved'],r['requested']);self.assertTrue(r['brief_sent'])
 def test_authenticated_retained_prefix_with_actual_intake_digest_is_valid(self):
  self.ctl(extra={'FAKE_WORKSPACE_MODE':'retained'});r=self.record()
  digest=__import__('hashlib').sha256(json.dumps({'intake_id':r['intake'],'project_id':r['project']},sort_keys=True).encode()).hexdigest()
  self.assertEqual(r['binding']['resolved'],'/retained/original/checkout/.local/hub-worktrees/'+digest)
  self.assertTrue(r['brief_sent']);self.assertEqual(self.count('start'),1)
 def test_watchdog_terminal_requires_successful_owned_stop_before_one_replacement(self):
  self.ctl();old=self.record();p=self.fake/'session.json';s=json.loads(p.read_text());s['state']='failed';p.write_text(json.dumps(s))
  self.ctl('check');self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),2)
  self.assertNotEqual(old['key'],self.record()['key'])
  history=self.state()/'managed'/(old['key']+'.retired.json');self.assertTrue(json.loads(history.read_text())['retired'])
  calls=[a[:2] for a in self.calls() if a[:2] in (['sessions','start'],['sessions','stop'])]
  self.assertEqual(calls,[['sessions','start'],['sessions','stop'],['sessions','start']]);self.assert_no_native_mutations()
 def test_watchdog_terminal_unknown_stop_retains_original_custody(self):
  # A transport/unknown STOP failure on an already-terminal session retains
  # custody (no replacement): only Hub's explicit 409 session_not_running
  # refusal authorizes retirement (intake 120ee511).
  self.ctl();old=self.record();p=self.fake/'session.json';s=json.loads(p.read_text());s['state']='stopped';s['stop_confirmed']=False;p.write_text(json.dumps(s))
  self.ctl('check',success=False,extra={'FAKE_STOP_FAIL':'1'})
  self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),1);self.assertEqual(self.record()['key'],old['key']);self.assertFalse(self.record()['retired'])
 def test_completed_exit_before_first_running_poll_pins_identity_and_requires_stop(self):
  self.ctl();r=self.record();r.update(binding=None,brief_sent=False)
  (self.state()/'managed/current.json').write_text(json.dumps(r))
  p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='completed-awaiting-review',stop_confirmed=False);p.write_text(json.dumps(s))
  self.ctl('check',success=False,extra={'FAKE_FOREIGN':'epoch'})
  self.assertIsNone(self.record()['binding']);self.assertEqual(self.count('stop'),0)
  self.ctl('check',success=False,extra={'FAKE_STOP_FAIL':'1'})
  self.assertEqual(self.record()['binding']['native'],s['native_id'])
  self.assertEqual(self.count('start'),1);self.assertFalse(self.record()['retired'])
  self.ctl('check',extra={'FAKE_STOP_REFUSED':'1'})
  self.assertEqual(self.count('start'),2);self.assert_no_native_mutations()
 def test_lost_session_needs_positive_stop_proof(self):
  self.ctl();p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='lost',stop_confirmed=False);p.write_text(json.dumps(s))
  self.ctl('check',success=False,extra={'FAKE_STOP_REFUSED':'1'})
  self.assertEqual(self.count('start'),1)
  self.ctl('check');self.assertEqual(self.count('start'),2)
 def test_lost_session_with_native_exit_confirmed_retires_on_409_and_replaces(self):
  # Intake dafea670: OOM-killed (exit -9) session marked lost with Hub
  # native_exit_confirmed=true for the bound native id and epoch must use a
  # fresh stop key and retire on explicit 409 session_not_running.
  self.ctl();old=self.record()
  self.ctl('restart',success=False,extra={'FAKE_STOP_RECORD_UNCONFIRMED':'1'})
  p=self.fake/'session.json';s=json.loads(p.read_text())
  s.update(state='lost',stop_confirmed=False,exit_code=-9,evidence={
   'session_id':old['id'],'native_id':s['native_id'],'epoch':s['epoch'],
   'exit_code':-9,'native_exit_confirmed':True,'failure_reason':'oom_killed','lost':True,
   'evidence':{'source':'aplexer_retirement','containment_empty':True,'native_exit':{'returncode':-9}},
  })
  p.write_text(json.dumps(s))
  # Non-409 STOP failure still retains custody.
  self.ctl('check',success=False,extra={'FAKE_STOP_FAIL':'1'})
  self.assertFalse(self.record()['retired']);self.assertEqual(self.record()['key'],old['key']);self.assertEqual(self.count('start'),1)
  # Explicit 409 session_not_running with a fresh stop key retires and starts replacement.
  self.ctl('check',extra={'FAKE_STOP_REPLAY_UNCONFIRMED':'1','FAKE_STOP_REFUSED':'1'})
  stops=[self.opt(a,'--key') for a in self.calls() if a[:2]==['sessions','stop']]
  self.assertEqual(len(stops),3)
  self.assertEqual(stops[0],old['key']+'-stop')
  self.assertTrue(all(k.startswith(old['key']+'-stop-') for k in stops[1:]),stops)
  self.assertNotEqual(stops[1],stops[2])
  self.assertEqual(self.count('start'),2);self.assertNotEqual(self.record()['key'],old['key']);self.assertTrue(self.record()['brief_sent'])
  history=json.loads((self.state()/'managed'/(old['key']+'.retired.json')).read_text())
  self.assertTrue(history['retired']);self.assertEqual(history['stopped_native'],s['native_id'])
  self.assert_no_native_mutations()
 def test_lost_session_without_matching_native_exit_confirmed_retains_custody(self):
  self.ctl();old=self.record();p=self.fake/'session.json';base=json.loads(p.read_text())
  cases=(
   ('no_evidence',None),
   ('not_confirmed',{'session_id':old['id'],'native_id':base['native_id'],'epoch':base['epoch'],'exit_code':-9,'native_exit_confirmed':False}),
   ('wrong_native',{'session_id':old['id'],'native_id':'ffffffff-1234-4123-a123-123456789012','epoch':base['epoch'],'exit_code':-9,'native_exit_confirmed':True}),
   ('wrong_epoch',{'session_id':old['id'],'native_id':base['native_id'],'epoch':base['epoch']+1,'exit_code':-9,'native_exit_confirmed':True}),
   ('wrong_session',{'session_id':'ffffffff-1234-4123-a123-123456789012','native_id':base['native_id'],'epoch':base['epoch'],'exit_code':-9,'native_exit_confirmed':True}),
  )
  for label,ev in cases:
   with self.subTest(case=label):
    s=dict(base,state='lost',stop_confirmed=False,exit_code=-9)
    if ev is not None:s['evidence']=ev
    p.write_text(json.dumps(s))
    self.ctl('check',success=False,extra={'FAKE_STOP_REFUSED':'1'})
    self.assertEqual(self.record()['key'],old['key']);self.assertFalse(self.record()['retired']);self.assertEqual(self.count('start'),1)
  stops=[self.opt(a,'--key') for a in self.calls() if a[:2]==['sessions','stop']]
  self.assertEqual(stops,[old['key']+'-stop']*len(cases))
  self.assert_no_native_mutations()
 def test_watchdog_terminal_stop_refused_still_retires(self):
  # Intake 120ee511: Hub refuses STOP on already-terminal sessions with 409
  # session_not_running. The durable terminal outcome retires so the watchdog
  # can open a fresh generation instead of deadlocking on managed_outcome_unconfirmed.
  self.ctl();old=self.record();p=self.fake/'session.json';s=json.loads(p.read_text());s['state']='failed';p.write_text(json.dumps(s))
  self.ctl('check',extra={'FAKE_STOP_REFUSED':'1'});self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),2)
  self.assertNotEqual(old['key'],self.record()['key'])
  history=self.state()/'managed'/(old['key']+'.retired.json');self.assertTrue(json.loads(history.read_text())['retired']);self.assert_no_native_mutations()
 def test_watchdog_unknown_transport_foreign_and_brief_ack_never_replace(self):
  self.ctl()
  for extra in ({'FAKE_SHOW_FAIL':'1'},{'FAKE_FOREIGN':'project'},{'FAKE_FOREIGN':'digest'}):
   with self.subTest(extra=extra):self.ctl('check',success=False,extra=extra)
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0)
  record=self.record();record['brief_sent']=False;(self.state()/'managed/current.json').write_text(json.dumps(record))
  out=self.ctl('check',extra={'FAKE_SEND_FAIL':'1'})
  self.assertIn('OK session=',out);self.assertNotIn('managed_outcome_unconfirmed',out)
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0);self.assertFalse(self.record()['brief_sent']);self.assert_no_native_mutations()
 def test_watchdog_resume_running_session_with_unconfirmed_brief_ack_is_ok(self):
  self.ctl()
  record=self.record();record['brief_sent']=False;(self.state()/'managed/current.json').write_text(json.dumps(record))
  for mode in ('failed','held'):
   with self.subTest(mode=mode):
    (self.state()/'restart_failures').write_text('3\n')
    out=self.ctl('check',extra={'FAKE_ACK':mode})
    self.assertIn('OK session=',out);self.assertNotIn('managed_outcome_unconfirmed',out)
    self.assertEqual((self.state()/'restart_failures').read_text().strip(),'0')
    self.assertFalse(self.record()['brief_sent'])
  self.assertEqual(self.count('start'),1);self.assertEqual(self.count('stop'),0);self.assert_no_native_mutations()
 def test_missing_tmpdir_uses_owned_repo_run_parent_and_cleans_only_new_tree(self):
  repo=self.home/'synthetic-repo';repo.mkdir(mode=0o700)
  with owned_fixture_parent(repo,None) as parent:
   self.assertEqual(parent.parent,repo/'.local/tmp');self.assertTrue(parent.name.startswith('ops-managed-run-'))
   self.assertEqual(parent.stat().st_mode&0o777,0o700);(parent/'owned').write_text('fixture')
   saved=parent
  self.assertFalse(saved.exists());self.assertTrue(repo.is_dir());self.assertFalse((repo/'.local').exists())
 def test_supplied_tmpdir_is_preserved_without_mode_or_environment_change(self):
  parent=self.home/'provided';parent.mkdir(mode=0o700);keep=parent/'keep';keep.write_text('preserve')
  before=parent.stat();environment=dict(os.environ)
  with owned_fixture_parent(self.home/'not-created',str(parent)) as observed:self.assertEqual(observed,parent)
  after=parent.stat();self.assertEqual((before.st_dev,before.st_ino,before.st_mode),(after.st_dev,after.st_ino,after.st_mode))
  self.assertEqual(keep.read_text(),'preserve');self.assertEqual(dict(os.environ),environment)
 def test_untrusted_tmpdir_or_fallback_component_refuses_without_chmod(self):
  unsafe=self.home/'unsafe';unsafe.mkdir(mode=0o775);unsafe.chmod(0o775)
  with self.assertRaises(RuntimeError):
   with owned_fixture_parent(self.home,str(unsafe)):self.fail('untrusted parent accepted')
  self.assertEqual(unsafe.stat().st_mode&0o777,0o775)
  repo=self.home/'symlink-repo';repo.mkdir(mode=0o700);(repo/'.local').symlink_to(unsafe,target_is_directory=True)
  with self.assertRaises(OSError):
   with owned_fixture_parent(repo,None):self.fail('symlink accepted')
  self.assertEqual(list(unsafe.iterdir()),[]);self.assertEqual(unsafe.stat().st_mode&0o777,0o775)
 def test_pre_deadline_rotation_writes_handoff_retains_inbox_and_replaces_cleanly(self):
  self.ctl()
  old=self.record()
  # Backdate started_at past MAX_SESSION_AGE and drop an unprocessed inbox item.
  old['started_at']=int(time.time())-120
  (self.state()/'managed/current.json').write_text(json.dumps(old))
  (self.state()/'last_start').write_text(str(old['started_at'])+'\n')
  inbox_item=self.home/'tmp/agent-reports/oncall/inbox/pending-alert.md'
  inbox_item.write_text('alert body\n')
  out=self.ctl('check',extra={'MAX_SESSION_AGE':'60','MAX_ONCALL_INBOX_AGE':'99999'})
  self.assertIn('pre-deadline graceful rotation',out)
  self.assertEqual(self.count('stop'),1);self.assertEqual(self.count('start'),2)
  self.assertNotEqual(old['key'],self.record()['key'])
  handoff=(self.home/'tmp/agent-reports/oncall/handoff.md').read_text()
  self.assertIn('planned pre-deadline rotation',handoff)
  self.assertIn('pending-alert.md',handoff)
  self.assertTrue(inbox_item.exists(),'inbox item must be retained across rotation')
  self.assertEqual((self.state()/'restart_failures').read_text().strip(),'0')
  self.assert_no_native_mutations()
 def test_oncall_send_waits_for_pending_replacement_to_bind_and_delivers_with_ack(self):
  self.ctl()
  # Simulate replacement in pending 'claimed' state on first show, then 'running' on second show.
  r=self.record();r['binding']=None;(self.state()/'managed/current.json').write_text(json.dumps(r))
  out=self.invoke([str(self.bin/'oncall-send'),'alert during replacement bind'],extra={'FAKE_FIRST_SHOW_CLAIMED':'1','FAKE_ACK':'hub2','OPS_SEND_BIND_WAIT':'10'})
  self.assertIn('DELIVERY=delivered',out)
  self.assertEqual(self.count('send'),2)
  self.assertIsNotNone(self.record()['binding'])
  self.assertEqual(len(list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))),1)
 def test_oncall_send_falls_back_to_queued_when_bound_ack_unconfirmed(self):
  self.ctl()
  result=subprocess.run([str(self.bin/'oncall-send'),'busy session alert'],text=True,capture_output=True,env={**self.env,'FAKE_SEND_FAIL':'1'})
  self.assertEqual(result.returncode,2)
  self.assertIn('DELIVERY=queued',result.stdout)
  self.assertEqual(len(list((self.home/'tmp/agent-reports/oncall/inbox').glob('*.md'))),1)
 def hub_auth_alerts(self):
  needs=self.home/'tmp/agent-reports/orchestrator/NEEDS_ALEXEY.md'
  return needs.read_text().count('recovery is HELD because the Hub credential') if needs.exists() else 0
 def test_rejected_hub_credential_is_a_named_self_clearing_hold(self):
  # 24 Dec 2026: the operator credential was revoked and every 3-minute run
  # ended in the same generic failure, 384 times, with one inbox file per run.
  self.ctl();inbox=self.home/'tmp/agent-reports/oncall/inbox';mark=self.state()/'hub_auth_blocked'
  starts,stops=self.count('start'),self.count('stop')
  for run in range(4):
   before=len(self.calls())
   if run==0:(self.fake/'auth-unanswered').write_text('2') # the hold must still open on this run
   out=self.ctl('check',extra={'FAKE_AUTH':'expired'})
   self.assertIn('HELD hub_auth_unavailable: Hub credential is expired',out)
   self.assertIn(' not running locally',out) # the bound native id is named with its local liveness
   self.assertNotIn('recovery FAILED',out);self.assertNotIn('OK session=',out)
   if run:
    # An open hold probes the credential and nothing else.
    self.assertEqual(self.calls()[before:],[['auth','status','--json']])
  self.assertFalse((self.state()/'restart_failures').exists())
  self.assertEqual([x.name for x in inbox.glob('watchdog-*.md')],['watchdog-oncall-hub-auth.md'])
  self.assertIn('hub auth login',(inbox/'watchdog-oncall-hub-auth.md').read_text())
  self.assertEqual(self.hub_auth_alerts(),1);self.assertTrue(mark.exists())
  self.assertEqual((self.count('start'),self.count('stop')),(starts,stops));self.assert_no_native_mutations()
  # The bound pane's local liveness is read from aplexer and named in the hold.
  (self.fake/'legacy.json').write_text(json.dumps([{'id':self.record()['binding']['native'],'phase':'running','worker_pid':os.getpid(),'tag':'unrelated','workspace':'/unrelated'}]))
  out=self.ctl('check',extra={'FAKE_AUTH':'expired'});self.assertIn(self.record()['binding']['native']+' running locally',out)
  (self.fake/'legacy.json').write_text('[]')
  # A slow Hub that cannot answer the probe keeps the open hold.
  before=len(self.calls())
  out=self.ctl('check');self.assertIn('probe inconclusive',out);self.assertTrue(mark.exists())
  self.assertEqual(self.calls()[before:],[['auth','status','--json']]*3) # bounded: three tries, then the run ends
  # The episode is alerted again only after HUB_AUTH_REALERT.
  self.ctl('check',extra={'FAKE_AUTH':'revoked','HUB_AUTH_REALERT':'0'});self.assertEqual(self.hub_auth_alerts(),2)
  # Login works again: the same timer run clears the hold and checks the role.
  out=self.ctl('check',extra={'FAKE_AUTH':'ok'})
  self.assertIn('Hub auth hold cleared after',out);self.assertIn('OK session=',out)
  self.assertFalse(mark.exists());self.assertFalse(any(inbox.glob('watchdog-*.md')))
  self.assertNotIn('HELD',self.ctl('check',extra={'FAKE_AUTH':'ok'}))
 def test_credential_hold_releases_into_recovery_of_a_dead_session(self):
  # The outage ledger: the replacement exited before its first running poll
  # while the credential was rejected. Nothing may be stopped or started
  # during the hold, and the first run after login replaces the dead session.
  self.ctl();r=self.record();r.update(binding=None,brief_sent=False)
  (self.state()/'managed/current.json').write_text(json.dumps(r))
  p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='failed',stop_confirmed=False);p.write_text(json.dumps(s))
  (self.state()/'restart_failures').write_text('384\n')
  for _ in range(2):
   out=self.ctl('check',extra={'FAKE_AUTH':'expired'})
   self.assertIn('HELD hub_auth_unavailable',out);self.assertIn('managed session unbound',out)
  self.assertEqual((self.state()/'restart_failures').read_text(),'384\n')
  self.assertEqual((self.count('start'),self.count('stop')),(1,0));self.assertIsNone(self.record()['binding'])
  out=self.ctl('check',extra={'FAKE_AUTH':'ok','FAKE_STOP_REFUSED':'1'})
  self.assertIn('Hub auth hold cleared after',out);self.assertIn('owned terminal Hub session',out)
  self.assertEqual(self.count('start'),2);self.assertNotEqual(self.record()['key'],r['key'])
  self.assertIn('OK session=',self.ctl('check',extra={'FAKE_AUTH':'ok'}))
  self.assertEqual((self.state()/'restart_failures').read_text().strip(),'0');self.assert_no_native_mutations()
 def test_unanswered_auth_probe_never_opens_a_hold(self):
  # A Hub timeout is not a credential verdict: the failure stays a counted failure.
  self.ctl()
  out=self.ctl('check',success=False,extra={'FAKE_SHOW_FAIL':'1'})
  self.assertIn('recovery FAILED (1 consecutive)',out);self.assertNotIn('HELD',out)
  self.assertFalse((self.state()/'hub_auth_blocked').exists())
  # A working login with a failing Hub call is a counted failure too.
  out=self.ctl('check',success=False,extra={'FAKE_SHOW_FAIL':'1','FAKE_AUTH':'ok'})
  self.assertIn('recovery FAILED (2 consecutive)',out);self.assertNotIn('HELD',out)
  # Neither is a host without a human profile, an unlisted state or a non-object answer.
  for n,mode in enumerate(('never_logged_in','unlisted','list'),3):
   out=self.ctl('check',success=False,extra={'FAKE_SHOW_FAIL':'1','FAKE_AUTH':mode,'ALERT_EVERY':'1000'})
   self.assertIn(f'recovery FAILED ({n} consecutive)',out);self.assertNotIn('HELD',out)
  self.assertFalse((self.state()/'hub_auth_blocked').exists())
  # An unusable HUB_AUTH_REALERT falls back to the default instead of muting the first alert.
  self.ctl('check',extra={'FAKE_AUTH':'expired','HUB_AUTH_REALERT':'soon'});self.assertEqual(self.hub_auth_alerts(),1)
 def test_repeated_recovery_failures_alert_on_the_second_then_every_twentieth(self):
  self.ctl();inbox=self.home/'tmp/agent-reports/oncall/inbox';seen=[]
  for prior in (0,1,2,18,19,20):
   (self.state()/'restart_failures').write_text(f'{prior}\n')
   out=self.ctl('check',success=False,extra={'FAKE_SHOW_FAIL':'1'})
   self.assertIn(f'recovery FAILED ({prior+1} consecutive)',out)
   seen.append(('ALERT:' in out,len(list(inbox.glob('watchdog-*.md')))))
   time.sleep(1.1) # alert file names carry a one-second timestamp
  self.assertEqual(seen,[(False,0),(True,1),(False,1),(False,1),(True,2),(False,2)])
 def test_hourly_inbox_instruction_retained(self):
  self.assertIn('Never put DataOps/dapier access in `NEEDS_ALEXEY.md`',(REPO/'ops/oncall/hourly-check.md').read_text())
 def test_terminal_stop_uses_fresh_key_per_attempt_after_unconfirmed_stop(self):
  # 2026-12-31 outage bug (a): an unconfirmed <key>-stop during overload stayed
  # stored in Hub and was replayed forever even after the session failed.
  self.ctl();old=self.record()
  # While the session is still running, STOP keeps the deterministic <key>-stop key.
  self.ctl('restart',success=False,extra={'FAKE_STOP_RECORD_UNCONFIRMED':'1'})
  self.ctl('restart',success=False,extra={'FAKE_STOP_REPLAY_UNCONFIRMED':'1'})
  running_stops=[self.opt(a,'--key') for a in self.calls() if a[:2]==['sessions','stop']]
  self.assertEqual(running_stops,[old['key']+'-stop',old['key']+'-stop'])
  # Once the session is terminal, each STOP attempt uses a fresh key so Hub
  # answers 409 session_not_running instead of replaying the old unconfirmed STOP.
  p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='failed',stop_confirmed=False);p.write_text(json.dumps(s))
  self.ctl('check',success=False,extra={'FAKE_STOP_REPLAY_UNCONFIRMED':'1','FAKE_STOP_RECORD_UNCONFIRMED':'1'})
  self.assertFalse(self.record()['retired']);self.assertEqual(self.record()['key'],old['key'])
  self.ctl('check',extra={'FAKE_STOP_REPLAY_UNCONFIRMED':'1','FAKE_STOP_REFUSED':'1'})
  all_stops=[self.opt(a,'--key') for a in self.calls() if a[:2]==['sessions','stop']]
  self.assertEqual(len(all_stops),4)
  self.assertTrue(all(k.startswith(old['key']+'-stop-') for k in all_stops[2:]),all_stops)
  self.assertNotEqual(all_stops[2],all_stops[3])
  self.assertNotEqual(self.record()['key'],old['key'])
  self.assertTrue(self.record()['brief_sent'])
  self.assert_no_native_mutations()
 def test_managed_route_treats_stale_quota_as_unknown_and_skips_disabled_families(self):
  # 2026-12-31 outage bug (b): stale go/gemini quota was read as exhausted and
  # fell through to glm-5.3-flash, whose glm-flash family is disabled in Hub.
  models=lambda muse='active',hyd='active',glm='disabled',muse_routable=True:json.dumps({'version':1,'families':[
   {'family':'muse','latest_model':'opencode-go/muse-ember-1.1','engine':'go','status':muse,'aliases':['muse-ember'],'policy_routes':['go-muse'],'routable':muse_routable and muse=='active'},
   {'family':'hydrogen','latest_model':'hydrogen','engine':'antigravity','status':hyd,'aliases':[],'policy_routes':['antigravity-hydrogen-medium'],'routable':hyd=='active'},
   {'family':'glm-flash','latest_model':'glm-5.3-flash','engine':'zcodex','status':glm,'aliases':['flash'],'policy_routes':['glm-flash-zcodex'],'routable':glm=='active'}]})
  pool=lambda prov,har,st,rem:dict(provider=prov,harness=[har],state=st,remaining_percent=rem,limit_reached=(st=='fresh' and rem==0))
  # 1. Both active providers stale, disabled zcodex fresh -> skips glm-flash, treats stale as unknown (keeps preferred go).
  q_both_stale=json.dumps({'pools':[pool('go','opencode','stale',None),pool('gemini','antigravity','stale',None),pool('zai','zcodex','fresh',95)]})
  self.ctl(extra={'FAKE_QUOTA':q_both_stale,'FAKE_MODELS':models()});self.assertEqual(self.opt(self.start_args(),'--engine'),'go')
  # 2. Preferred go stale, fallback gemini fresh -> prefers confirmed fresh active route over stale/unknown.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  q_go_stale_gem_fresh=json.dumps({'pools':[pool('go','opencode','stale',None),pool('gemini','antigravity','fresh',80),pool('zai','zcodex','fresh',95)]})
  self.ctl(extra={'FAKE_QUOTA':q_go_stale_gem_fresh,'FAKE_MODELS':models()});self.assertEqual(self.opt(self.start_args(),'--engine'),'antigravity')
  # 3. Preferred go exhausted (0%), fallback gemini stale, zcodex fresh+disabled -> skips exhausted go and disabled zcodex, picks stale/unknown gemini.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  q_go_zero_gem_stale=json.dumps({'pools':[pool('go','opencode','fresh',0),pool('gemini','antigravity','stale',None),pool('zai','zcodex','fresh',95)]})
  self.ctl(extra={'FAKE_QUOTA':q_go_zero_gem_stale,'FAKE_MODELS':models()});self.assertEqual(self.opt(self.start_args(),'--engine'),'antigravity')
  # 4. Both active providers exhausted (0%), disabled zcodex fresh -> holds start instead of launching disabled family.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  q_active_zero=json.dumps({'pools':[pool('go','opencode','fresh',0),pool('gemini','antigravity','fresh',0),pool('zai','zcodex','fresh',95)]})
  out=self.ctl(success=False,extra={'FAKE_QUOTA':q_active_zero,'FAKE_MODELS':models()})
  self.assertIn('a new start is held',out);self.assertEqual(self.count('start'),0)
  # 5. Quota unavailable while muse is not routable -> skips non-routable muse and pins antigravity.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  self.ctl(extra={'FAKE_MODELS':models(muse_routable=False)});self.assertEqual(self.opt(self.start_args(),'--engine'),'antigravity')
  # 6. Multi-pool go (shared-go exhausted + go-orin stale/<=25%) and gemini <=2% floor match Hub2 routing-pool.ts.
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  q_multi_go=json.dumps({'pools':[
   {'provider':'go','account':'shared-go','engines':['go'],'routing':'enabled','state':'exhausted','remaining_percent':0},
   {'provider':'go','account':'go-orin','engines':['go'],'routing':'enabled','state':'stale','remaining_percent':None},
   {'provider':'gemini','account':'gemini','engines':['antigravity'],'routing':'enabled','state':'stale','remaining_percent':None},
   {'provider':'zai','account':'zai-central','engines':['zcodex'],'routing':'enabled','state':'fresh','remaining_percent':95}]})
  self.ctl(extra={'FAKE_QUOTA':q_multi_go,'FAKE_MODELS':models()});self.assertEqual(self.opt(self.start_args(),'--engine'),'antigravity')
  shutil.rmtree(self.home/'tmp',ignore_errors=True);(self.fake/'hub.jsonl').unlink(missing_ok=True)
  q_floors=json.dumps({'pools':[
   {'provider':'go','account':'shared-go','engines':['go'],'routing':'enabled','state':'exhausted','remaining_percent':0},
   {'provider':'go','account':'go-orin','engines':['go'],'routing':'enabled','state':'fresh','remaining_percent':20},
   {'provider':'gemini','account':'gemini','engines':['antigravity'],'routing':'enabled','state':'fresh','remaining_percent':1.5},
   {'provider':'zai','account':'zai-central','engines':['zcodex'],'routing':'enabled','state':'fresh','remaining_percent':95}]})
  out=self.ctl(success=False,extra={'FAKE_QUOTA':q_floors,'FAKE_MODELS':models()})
  self.assertIn('a new start is held',out);self.assertEqual(self.count('start'),0)
  self.assert_no_native_mutations()
 def test_completed_requires_exact_stop_refusal(self):
  self.ctl();old=self.record()
  p=self.fake/'session.json';s=json.loads(p.read_text());s.update(state='completed-awaiting-review',stop_confirmed=False);p.write_text(json.dumps(s))
  for error in ('503 (native_session_not_running)','503 (session_not_running)','409 (native_session_not_running)','409 (session_not_running) junk'):
   self.ctl('check',success=False,extra={'FAKE_STOP_ERROR':error})
   self.assertEqual(self.count('start'),1);self.assertEqual(self.record()['key'],old['key']);self.assertFalse(self.record()['retired'])
  self.assertEqual(self.count('stop'),4)

 def test_saved_session_bare_400_reconciles_without_second_start(self):
  out=self.ctl(extra={'FAKE_SAVED_400':''})
  self.assertIn('unverified start 400',out)
  self.assertEqual(self.count('start'),1);self.assertTrue(self.record()['brief_sent'])
  self.assertEqual(self.record()['route']['engine'],'go')

 def test_unknown_or_malformed_400_retains_request(self):
  for suffix in (' (new_error)',' (model_family_not_active) junk',' (model_family_not_active'):
   with self.subTest(suffix=suffix):
    shutil.rmtree(self.home/'tmp',ignore_errors=True)
    (self.fake/'hub.jsonl').unlink(missing_ok=True)
    out=self.ctl(extra={'FAKE_SAVED_400':suffix})
    self.assertIn('unverified start 400',out);self.assertEqual(self.count('start'),1)

 def test_mismatched_refusal_key_retains_route_even_with_clear_intake(self):
  out=self.ctl(success=False,extra={'FAKE_START_400_ENGINES':'go','FAKE_HINT_KEY':'different'})
  self.assertIn('unverified start 400',out)
  start=next(a for a in self.calls() if a[:2]==['sessions','start'])
  self.assertEqual(self.record()['key'],self.opt(start,'--key'))
  self.assertEqual(self.record()['route']['engine'],'go');self.assertTrue(self.record()['submitted'])

 def test_route_rotation_after_previous_failed_dispatch(self):
  self.ctl(extra={'FAKE_START_400_ENGINES':'go','FAKE_INTAKE_PROOF':'previous'})
  starts=[a for a in self.calls() if a[:2]==['sessions','start']]
  self.assertEqual([self.opt(a,'--engine') for a in starts],['go','antigravity'])
  self.assertNotEqual(self.opt(starts[0],'--key'),self.opt(starts[1],'--key'))
  self.assertTrue(self.record()['brief_sent'])

 def test_route_rotation_needs_both_absence_proofs(self):
  for case in ('visible','show_failure','active_dispatch','missing_session_field','same','running'):
   with self.subTest(case=case):
    shutil.rmtree(self.home/'tmp',ignore_errors=True)
    for f in ('hub.jsonl','dispatch.json','session.json'):(self.fake/f).unlink(missing_ok=True)
    extra={'FAKE_START_400_ENGINES':'go','FAKE_INTAKE_PROOF':case}
    if case=='show_failure':extra['FAKE_SHOW_FAIL']='1'
    if case=='visible':extra={'FAKE_SAVED_400':' (model_family_not_active)'}
    out=self.ctl(success=False,extra=extra)
    self.assertIn('without confirmed absence',out);self.assertEqual(self.count('start'),1)
    self.assertTrue(self.record()['submitted']);self.assertEqual(self.record()['route']['engine'],'go')

 def test_start_400_refusal_clears_saved_route_and_reselects(self):
  # 2026-12-31 outage bug (c): a route refused with HTTP 400 stayed saved in
  # current.json with submitted=True and was retried forever.
  # 1. Immediate 400 on preferred go (even after a stale-CLI stderr Note:) clears
  #    the route, rotates the unbound key (avoiding picker_draw_conflict), and re-selects antigravity.
  out=self.ctl(extra={'FAKE_START_400_ENGINES':'go','FAKE_STALE_CLI_NOTE':'1'})
  self.assertIn('Session HTTP request failed with status 400 (model_family_not_active)',out)
  self.assertIn('Hub refused route on go with HTTP 400; re-selecting route',out)
  starts=[a for a in self.calls() if a[:2]==['sessions','start']]
  self.assertEqual([self.opt(a,'--engine') for a in starts],['go','antigravity'])
  self.assertNotEqual(self.opt(starts[0],'--key'),self.opt(starts[1],'--key'))
  self.assertEqual(len(list((self.state()/'managed').glob('*.brief'))),1)
  self.assertEqual(self.record()['route']['engine'],'antigravity');self.assertTrue(self.record()['brief_sent'])
  # 2. When every route is refused with 400, current.json has submitted=False and no pinned route.
  shutil.rmtree(self.home/'tmp',ignore_errors=True)
  for f in ('hub.jsonl','picker-draw.json'):(self.fake/f).unlink(missing_ok=True)
  self.ctl(success=False,extra={'FAKE_START_400_ENGINES':'go,antigravity,zcodex'})
  unpinned=self.record();self.assertFalse(unpinned['submitted']);self.assertNotIn('route',unpinned)
  self.ctl('check');self.assertEqual(self.record()['key'],unpinned['key']);self.assertEqual(self.record()['route']['engine'],'go')
  self.assertIn('OK session=',self.ctl('check'))
  # 3. Pre-existing ledger already stuck with submitted=True and a 400-refused zcodex route unpins on StartReplay and recovers.
  shutil.rmtree(self.home/'tmp',ignore_errors=True)
  for f in ('hub.jsonl','picker-draw.json'):(self.fake/f).unlink(missing_ok=True)
  self.ctl(success=False,extra={'FAKE_START_REJECT':'1'})
  stuck=self.record()
  stuck['route']={'engine':'zcodex','model':'glm-5.3-flash','effort':'medium','policy':'glm-flash-zcodex'}
  (self.state()/'managed/current.json').write_text(json.dumps(stuck))
  (self.fake/'session.json').write_text(json.dumps({'id':'unrelated'}))
  (self.fake/'dispatch.json').write_text(json.dumps({'intake':{
   'id':stuck['intake'],'project':stuck['project'],'status':'open','session_id':None,'dispatch':None}}))
  out=self.ctl('check',extra={'FAKE_START_400_ENGINES':'zcodex'})
  self.assertIn('Hub refused route on zcodex with HTTP 400; re-selecting route',out)
  recovered=self.record();self.assertNotEqual(recovered['key'],stuck['key']);self.assertEqual(recovered['route']['engine'],'go');self.assertTrue(recovered['brief_sent'])
  self.assertIn('OK session=',self.ctl('check'))
  # 4. Post-picker workspace_unavailable 400 does NOT blame/switch the route or hit 409 picker_draw_conflict.
  shutil.rmtree(self.home/'tmp',ignore_errors=True)
  for f in ('hub.jsonl','picker-draw.json'):(self.fake/f).unlink(missing_ok=True)
  (self.fake/'session.json').write_text(json.dumps({'id':'unrelated'}))
  (self.fake/'dispatch.json').write_text(json.dumps({'intake':{
   'id':recovered['intake'],'project':recovered['project'],'status':'open','session_id':None,'dispatch':None}}))
  out=self.ctl(success=False,extra={'FAKE_START_WORKSPACE_400':'1'})
  self.assertNotIn('re-selecting route',out)
  ws_retained=self.record();self.assertTrue(ws_retained['submitted']);self.assertEqual(ws_retained['route']['engine'],'go')
  self.assertIn('OK session=',self.ctl('check'))
  self.assertEqual(self.record()['key'],ws_retained['key']);self.assertEqual(self.record()['route']['engine'],'go')
  self.assert_no_native_mutations()
if __name__=='__main__':
 with owned_fixture_parent(REPO,os.environ.get('TMPDIR')) as FIXTURE_PARENT:
  unittest.main(argv=['session-ctl.test.sh'],verbosity=2)
PY_TESTS
