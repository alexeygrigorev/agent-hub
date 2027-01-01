import errno
import json
import math
import hashlib
import io
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_hub_host.agent import Bridge, Journal, offer_ack_frame, OfferAcknowledgement, OfferAcknowledgementInterrupted
from agent_hub_host import native_launch, resource_admission
from agent_hub_host.client import ApiError, Client, save_config
from agent_hub_host.cli import main as cli_main


STRICT_SEND_HELP = '--strict --enter --expect-tag --expect-workspace --expect-created-at-ms --idempotency-key --deadline-ms'


class FakeNative:
    def __init__(self):
        self.calls, self.process, self.fail_send = [], None, False
        self.help_snapshots = []

    def __call__(self, args, **options):
        self.calls.append((args, options))
        command = args[1:]
        if command == ['send', '--help']:
            # Feature discovery has no target/text/input and never mutates a worker.
            if options.get('input') is not None:
                raise AssertionError('read-only help must not carry input')
            before = json.loads(json.dumps(self.process))
            result = subprocess.CompletedProcess(args, 0, STRICT_SEND_HELP, '')
            self.help_snapshots.append((before, json.loads(json.dumps(self.process))))
            return result
        if "start" in command[:1]:
            child = args[args.index("--") + 1:]
            tag = args[args.index("--tag") + 1]
            created = int(time.time() * 1000) - 1000
            self.process = {"id": "1b2f9c3e-4d5a-46b7-8c9d-0e1f2a3b4c5d", "tag": tag,
                            "workspace": options["cwd"], "engine": "codex", "created_at_ms": created,
                            "command": child, "phase": "running"}
            # The native worker proves its first action with a whoami artifact.
            task = tag[len("task-"):]
            artifact = Path(options["cwd"]) / ".local" / f"first-action-{task}.json"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(json.dumps({"id": self.process["id"], "tag": tag,
                "workspace": options["cwd"], "command": child, "phase": "working",
                "schema_version": 2, "worker_pid": os.getpid() + 7,
                "updated_at_ms": created + 500, "boot_id": "fixture"}))
            return subprocess.CompletedProcess(args, 0, json.dumps(self.process), "")
        if command[0] == "list":
            rows = [{**self.process, 'schema_version': 1}] if self.process else []
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
        if command[0] == "status":
            return subprocess.CompletedProcess(args, 0 if self.process else 1, json.dumps(self.process), "")
        if command[0] == 'send' and '--strict' in command:
            if self.fail_send:
                raise subprocess.TimeoutExpired(args, options['timeout'])
            operation = command[command.index('--idempotency-key')+1]
            deadline = int(command[command.index('--deadline-ms')+1])
            digest = hashlib.sha256(json.dumps([command[1], operation,
                command[command.index('--expect-tag')+1], command[command.index('--expect-workspace')+1],
                int(command[command.index('--expect-created-at-ms')+1]), deadline, options['input']], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            receipt = {'version':1,'session_id':command[1],'operation_id':operation,'request_sha256':digest,
                'deadline_ms':deadline,'status':'submitted_verified','mutation':True,'landed':True,'submitted':True,
                'consumed':None,'reason':'submission_observed',**getattr(self,'strict_changes',{})}
            return subprocess.CompletedProcess(args, 0 if receipt['status']=='submitted_verified' else 4, json.dumps(receipt), '')
        if command[0] == "send" and self.fail_send:
            raise TimeoutError()
        if command[0] == "kill":
            self.process.update(phase="exited", exit={"code": 143, "exited_at_ms": int(time.time()*1000)}, containment_empty=True)
        return subprocess.CompletedProcess(args, 0, "hello", "")


class FakeClient:
    def __init__(self):
        self.calls, self.fail = [], False
        self.base_url='http://127.0.0.1:1'

    def request(self, method, path, body=None, key=None, timeout=None):
        if self.fail:
            raise ApiError("unavailable")
        self.calls.append((method, path, body, key))
        if path.endswith("/admission"):
            return {"launch_allowed": True, "epoch": body["epoch"],
                    "runtime_deadline": int((time.time()+600)*1000)}
        if path.endswith('/credentials'):
            return {'token':'worker-token-'+'x'*40,'expires_at':int((time.time()+30)*1000),'session_id':path.split('/')[3],
                    'operation_id':body['operation_id'],'epoch':body['epoch'],'machine_id':'machine-1',
                    'intake_id':'intake-1','project_id':'org/repo','actor':'session:'+path.split('/')[3]}
        return {}


class HostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = Journal(self.root / "private/journal.sqlite")
        self.native, self.client = FakeNative(), FakeClient()
        self.bridge = Bridge(self.client, self.journal, [self.root], ["codex"],
                             executable=os.sys.executable, runner=self.native,
                             launcher_config={"private_provider_homes": True, "argv": [os.sys.executable], "config_dir": str(self.root / "launcher"),
                                              "routes": {"codex": {"provider": "codex"}}},machine_id='machine-1')
        # This synthetic native fixture explicitly implements both modes.
        self.bridge.launcher.capabilities=lambda:{'codex':{'headless','interactive'}}
        # Model-process fixtures isolate lifecycle semantics from real provider
        # APIs. test_providers separately verifies the actual materializer ABI.
        def provision_fixture(client,offer,launch,*args):
            launch['account_id']='synthetic-account'
            # Lifecycle fixtures isolate Bridge semantics from the provider gate:
            # no provider home means the adapter skips the final admission recheck.
            return None
        provisioning=patch('agent_hub_host.providers.provision',side_effect=provision_fixture)
        provisioning.start()
        self.addCleanup(provisioning.stop)
        # Existing lifecycle fixtures never inspect the operator's real login.
        auth = patch('agent_hub_host.agent.local_claude_missing_contexts', return_value=[])
        self.auth_observer = auth.start()
        self.addCleanup(auth.stop)
        # Lifecycle fixtures run against synthetic physical-RAM samples; dedicated
        # admission tests narrow this holder to exact boundaries. Foreign fixtures
        # reuse HostTests.setUp and inherit the same synthetic sampler.
        self.sample_available = [64 * 1024**3]
        self.bridge.resource_sample = lambda deadline: self.sample_available[0]

    def tearDown(self):
        # This fixture owns the asynchronous census and its thread-local journal.
        from agent_hub_host.launch_reaper import observation_thread
        thread = observation_thread(self.bridge)
        if thread is not None:
            thread.join(10)
            self.assertFalse(thread.is_alive(), 'fixture census did not settle before cleanup')
        self.journal.db.close()
        self.temp.cleanup()

    def test_heartbeat_local_source_is_mode_engine_account_bound_and_canonical_only(self):
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kw: captured.append((args, kw))
        self.bridge.launcher.config = {'routes': {k: dict(v) for k, v in LOCAL_ROUTES.items()}}
        self.bridge.engines = {'codex', 'claude', 'go', 'zai', 'antigravity', 'shell', 'unavailable'}
        self.bridge.launcher.capabilities = lambda: {'codex': {'headless', 'interactive'}, 'claude': {'headless'},
            'go': {'headless'}, 'zai': {'headless'}, 'antigravity': {'headless', 'interactive'}, 'shell': {'headless'}, 'codex-orin': {'headless', 'interactive'}}
        self.bridge.heartbeat(['worker'], include_native_sessions=False)
        flags = {v for v in captured[-1][0][2] if v.startswith('credentials:')}
        self.assertEqual(flags, {'credentials:local:headless:codex:codex', 'credentials:local:interactive:codex:codex',
            'credentials:local:headless:claude:claude', 'credentials:local:headless:go:shared-go',
            'credentials:local:headless:zai:zai-central', 'credentials:local:headless:antigravity:gemini',
            'credentials:local:interactive:antigravity:gemini'})
        self.assertNotIn('codex-orin', str(flags))
        self.assertLessEqual(len(captured[-1][0][2]), 32)
        self.bridge.launcher.config['private_provider_homes'] = True
        self.bridge.heartbeat([], include_native_sessions=False)
        self.assertFalse(any(v.startswith('credentials:') for v in captured[-1][0][2]))
        self.bridge.launcher.config['private_provider_homes'] = False
        self.bridge.launcher.config['routes']['codex']['profile'] = 'custom-secret-profile'
        self.bridge.launcher.config['routes']['antigravity']['account_id'] = 'custom-account'
        self.bridge.heartbeat([], include_native_sessions=False)
        flags = [v for v in captured[-1][0][2] if v.startswith('credentials:')]
        self.assertFalse(any(':codex:' in v or ':antigravity:' in v for v in flags))
        self.assertNotIn('custom-secret-profile', json.dumps(captured[-1]))
        self.assertNotIn('custom-account', json.dumps(captured[-1]))

    def test_heartbeat_withdraws_preflight_held_engine_until_real_check_passes(self):
        # Intake f488c75c AC3: after the go bootstrap refused its auth preflight,
        # the host stops advertising go until a real health check passes, then sends
        # engine_health_checks on heartbeat and restores go.
        from agent_hub_host import agent as agent_module
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kw: captured.append((args, kw)) or {'ok': True}
        self.bridge.launcher.config = {'routes': {k: dict(v) for k, v in LOCAL_ROUTES.items()}}
        self.bridge.engines = {'codex', 'go'}
        self.bridge.launcher.capabilities = lambda: {'codex': {'headless'}, 'go': {'headless'}}
        # Integer seconds make the exact probe boundary deterministic.
        now_mono = int(time.monotonic())
        self.bridge._engine_preflight_holds = {'go': now_mono}
        self.bridge._engine_preflight_last_probe = {'go': now_mono}
        self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(captured[-1][0][1], ['codex'])
        self.assertFalse(any(':go' in v for v in captured[-1][0][2]))
        # Time alone (even >30m) does NOT restore go without a passing health check.
        self.bridge._engine_preflight_holds = {'go': now_mono - agent_module.ENGINE_PREFLIGHT_HOLD_S * 2}
        self.bridge._engine_preflight_last_probe = {'go': now_mono}
        self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(captured[-1][0][1], ['codex'])
        # Real health check passes -> hold cleared and engine_health_checks sent on next heartbeat.
        self.bridge.probe_engine_health = lambda engine: (True, None)
        self.bridge.check_held_engines_once(now=now_mono + agent_module.ENGINE_PREFLIGHT_PROBE_INTERVAL_S, wall_now_ms=1_800_000_000_000)
        self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(captured[-1][0][1], ['codex', 'go'])
        self.assertIn('credentials:local:headless:go:shared-go', captured[-1][0][2])
        self.assertEqual(captured[-1][1].get('engine_health_checks'), {'go': {'ok': True, 'checked_at': 1_800_000_000_000}})

    def test_scoped_missing_local_claude_keeps_engine_modes_and_unverified_source_hint(self):
        from agent_hub_host import agent as agent_module
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kwargs: captured.append(args)
        self.bridge.launcher.config = {'routes': {key: dict(value) for key, value in LOCAL_ROUTES.items()}}
        self.bridge.engines = {'claude'}
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless', 'interactive', 'effort'}}
        self.auth_observer.return_value = ['auth:missing:l:h:claude:' + 'x'*43 + ':1800000000']
        # Unknown default auth (refresh material, overrides, keychain, unreadable)
        # keeps the unverified source hint; only engine/mode support is asserted.
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(captured[-1][1], ['claude'])
        flags = captured[-1][2]
        self.assertIn('modes:v1:claude:hi', flags)
        self.assertNotIn('interactive:claude', flags)  # superseded by the modes declaration
        self.assertIn(self.auth_observer.return_value[0], flags)
        self.assertIn('credentials:local:headless:claude:claude', flags)
        self.assertIn('credentials:local:interactive:claude:claude', flags)
        self.assertLessEqual(len(flags), 32)
        self.auth_observer.return_value *= 2
        # Intake 2a10faf7: the two protocol markers are reserved, so this
        # overflow sheds a credential hint and the auth observations instead
        # of dropping repo-only placement.
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless','interactive', *('cap'+str(i) for i in range(27))}}
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(len(captured[-1][2]),32)
        self.assertIn('repo-identity:v1', captured[-1][2])
        self.assertIn('workspace-preflight:v1', captured[-1][2])
        self.assertIn('credentials:local:headless:claude:claude',captured[-1][2])
        self.assertNotIn('credentials:local:interactive:claude:claude',captured[-1][2])
        self.assertFalse(any(flag.startswith('auth:missing:') for flag in captured[-1][2]))
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless','interactive', *('cap'+str(i) for i in range(40))}}
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertEqual(len(captured[-1][2]),32)
        self.assertFalse(any(flag.startswith('auth:missing:') for flag in captured[-1][2]))
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless','interactive','effort'}}
        self.auth_observer.side_effect = RuntimeError('synthetic-secret')
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertIn('credentials:local:headless:claude:claude', captured[-1][2])
        self.assertFalse(any(flag.startswith('auth:missing:') for flag in captured[-1][2]))
        self.auth_observer.reset_mock()
        self.auth_observer.side_effect = None
        self.auth_observer.return_value = []
        self.bridge.launcher.config['routes']['claude'] = {'provider': 'claude', 'profile': 'custom'}
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge.heartbeat([], include_native_sessions=False)
        self.auth_observer.assert_not_called()
        self.assertFalse(any(flag.startswith('credentials:') for flag in captured[-1][2]))

    def test_known_negative_default_claude_withdraws_source_hint_but_keeps_modes(self):
        # Intake 7243b7c0: a known-negative default local Claude login (no
        # access AND no refresh material, no alternate source for the effective
        # home/profile/environment) must not be promoted into authenticated
        # eligibility. Engine/mode support stays advertised for explicit
        # requests; only the credentials:local source hint is withdrawn. No
        # network probes, refreshes, writes, or expiry-only rejection: refresh
        # material, overrides, keychain and unknown platforms stay unverified.
        from agent_hub_host import agent as agent_module
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kwargs: captured.append(args)
        self.bridge.launcher.config = {'routes': {key: dict(value) for key, value in LOCAL_ROUTES.items()}}
        self.bridge.engines = {'claude'}
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless', 'interactive', 'effort'}}
        self.auth_observer.return_value = ['auth:missing:l:h:claude:' + 'x'*43 + ':1800000000']
        with patch.object(agent_module, '_default_claude_auth_state', return_value='missing'):
            self.bridge.heartbeat([], include_native_sessions=False)
        flags = captured[-1][2]
        self.assertEqual(captured[-1][1], ['claude'])
        self.assertIn('modes:v1:claude:hi', flags)
        self.assertIn(self.auth_observer.return_value[0], flags)
        self.assertFalse(any(v.startswith('credentials:local:') and ':claude:' in v for v in flags))
        # Refresh material stays unverified (not withdrawn on expiry alone).
        for state in ('unknown',):
            with patch.object(agent_module, '_default_claude_auth_state', return_value=state):
                self.bridge.heartbeat([], include_native_sessions=False)
            flags = captured[-1][2]
            self.assertIn('credentials:local:headless:claude:claude', flags)
            self.assertIn('credentials:local:interactive:claude:claude', flags)
        # An expiry probe alone never rejects a refreshable/unknown login:
        # expired is only emitted for a known-negative default.
        import time as _time
        with patch.object(agent_module, '_default_claude_auth_state', return_value='missing'):
            self.bridge._claude_auth_cache = ('expired', _time.monotonic())
            self.bridge._claude_auth_probing = False
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertIn('auth:expired:l:claude', captured[-1][2])
        with patch.object(agent_module, '_default_claude_auth_state', return_value='unknown'):
            self.bridge._claude_auth_cache = ('expired', _time.monotonic())
            self.bridge._claude_auth_probing = False
            self.bridge.heartbeat([], include_native_sessions=False)
        self.assertNotIn('auth:expired:l:claude', captured[-1][2])
        self.assertIn('credentials:local:headless:claude:claude', captured[-1][2])

    def test_full_engine_fleet_keeps_repository_identity_and_qualified_workspaces(self):
        # Intake a59390a6: hetzner-aplexer with zai/zcodex filled all 32 legacy slots with
        # engine hints, shed repo-identity:v1 and every workspace:repo-* token, and Hub
        # refused repo-only starts with 503 repository_workspace_unavailable.
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kwargs: captured.append(args)
        self.bridge.launcher.config = {'routes': {key: dict(value) for key, value in LOCAL_ROUTES.items()}}
        self.bridge.launcher.managed_claude_readiness = lambda: True
        self.auth_observer.return_value = []
        engines = ['antigravity', 'claude', 'codex', 'go', 'shell', 'zai', 'zcodex']
        full = {'headless', 'interactive', 'effort', 'goal'}
        self.bridge.engines = set(engines)
        self.bridge.launcher.capabilities = lambda: {'antigravity': {'headless', 'interactive', 'effort'},
            'claude': set(full), 'codex': set(full), 'go': {'headless', 'interactive'}, 'shell': {'headless'},
            'zai': set(full), 'zcodex': set(full)}
        qualified = 'workspace:repo-' + 'a' * 59
        class Advertisement:
            def tags(self):
                return ['workspace:relay', qualified]
        self.bridge.advertisement = Advertisement()
        self.bridge.heartbeat([], include_native_sessions=False)
        flags = captured[-1][2]
        legacy = [flag for flag in flags if not flag.startswith('workspace:')]
        self.assertLessEqual(len(legacy), 32)
        for marker in ('repo-identity:v1', 'workspace-preflight:v1', 'purpose:orchestrate:v1', 'managed:hub-claude:opus:medium:v1',
                       'credentials:local:interactive:claude:claude', 'goal:zcodex', 'effort:zai'):
            self.assertIn(marker, flags)
        self.assertIn(qualified, flags)
        self.assertNotIn('workspace:inventory-overflow', flags)
        for engine in engines:
            self.assertNotIn('interactive:' + engine, flags)
        self.assertIn('modes:v1:zcodex:hi', flags)
        self.assertIn('modes:v1:shell:h', flags)

    def test_overflowed_heartbeat_reserves_repository_markers_and_qualified_workspaces(self):
        # Intake 2a10faf7: engine/credential/resource hints past the 32
        # legacy slots shed the hints, never repo-identity:v1,
        # workspace-preflight:v1 or the qualified workspace:repo-* tokens.
        from agent_hub_host.native_launch import LOCAL_ROUTES
        captured = []
        self.client.heartbeat = lambda *args, **kwargs: captured.append(args)
        self.bridge.launcher.config = {'routes': {key: dict(value) for key, value in LOCAL_ROUTES.items()}}
        self.auth_observer.return_value = []
        engines = ['antigravity', 'claude', 'codex', 'go', 'shell', 'zai', 'zcodex']
        full = {'headless', 'interactive', 'effort', 'goal'}
        self.bridge.engines = set(engines)
        self.bridge.launcher.capabilities = lambda: {'antigravity': {'headless', 'interactive', 'effort'},
            'claude': set(full), 'codex': set(full), 'go': {'headless', 'interactive'}, 'shell': {'headless'},
            'zai': set(full), 'zcodex': set(full)}
        qualified = ['workspace:repo-' + 'a' * 59, 'workspace:repo-' + 'b' * 59]
        resource_tags = ['resource-fixture:' + str(i) for i in range(8)]
        class Advertisement:
            def tags(self):
                return list(resource_tags) + ['workspace:relay'] + qualified
        self.bridge.advertisement = Advertisement()
        self.bridge.heartbeat([], include_native_sessions=False)
        flags = captured[-1][2]
        legacy = [flag for flag in flags if not flag.startswith('workspace:')]
        self.assertLessEqual(len(legacy), 32)
        self.assertIn('repo-identity:v1', flags)
        self.assertIn('workspace-preflight:v1', flags)
        for token in qualified:
            self.assertIn(token, flags)
        self.assertNotIn('workspace:inventory-overflow', flags)
        # The overflow shed credential hints (10 without overflow), not markers.
        self.assertLess(len([flag for flag in legacy if flag.startswith('credentials:local:')]), 10)
        # Engine declarations alone overflow the bound: the reserved markers
        # are restored by evicting the engine tail, never by dropping
        # repo-only placement.
        self.bridge.engines = {'shell'}
        self.bridge.launcher.capabilities = lambda: {'shell': {'headless'} | {'cap%d' % i for i in range(40)}}
        self.bridge.heartbeat([], include_native_sessions=False)
        flags = captured[-1][2]
        legacy = [flag for flag in flags if not flag.startswith('workspace:')]
        self.assertLessEqual(len(legacy), 32)
        self.assertIn('repo-identity:v1', flags)
        self.assertIn('workspace-preflight:v1', flags)
        for token in qualified:
            self.assertIn(token, flags)
        self.assertNotIn('workspace:inventory-overflow', flags)

    def test_optional_wake_negotiation_uses_only_spare_legacy_slots_and_preserves_workspaces(self):
        probes = []
        self.bridge.strict_wake_supported = lambda: probes.append(True) or True
        captured = []
        self.client.heartbeat = lambda *args, **kwargs: captured.append(args)
        self.bridge.engines = {'shell'}
        self.bridge.launcher.capabilities = lambda: {'shell': {'headless'}}
        workspace = 'workspace:ordinary-existing-root'
        # Intake 6b3b340c: purpose:orchestrate:v1 is a required placement marker
        # and takes its free slot before the optional wake negotiation.
        for count in (26, 27):
            with self.subTest(resource_tags=count):
                tags = ['resource-fixture:' + str(i) for i in range(count)]
                class Advertisement:
                    def tags(self):
                        return tags + [workspace]
                self.bridge.advertisement = Advertisement()
                before = len(probes)
                self.bridge.heartbeat([], include_native_sessions=False)
                self.assertEqual(len(probes)-before, 1 if count == 26 else 0)
                flags = captured[-1][2]
                legacy = tags + ['headless', 'modes:v1:shell:h', 'repo-identity:v1', 'workspace-preflight:v1', 'purpose:orchestrate:v1']
                self.assertEqual(flags, legacy + (['session-wakes:strict-inbox:v1'] if count == 26 else []) + [workspace])
                self.assertEqual(len([flag for flag in flags if not flag.startswith('workspace:')]), 32)
                self.assertEqual(captured[-1][1], ['shell'])
                self.auth_observer.assert_not_called()

    def test_known_missing_observation_does_not_gate_explicit_launch_validation(self):
        self.bridge.engines.add('claude')
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless'}}
        self.auth_observer.return_value = ['auth:missing:l:h:claude:' + 'x'*43 + ':1800000000']
        offer = self.offer()
        offer['launch'].update(engine='claude', model='sonnet')
        self.assertEqual(self.bridge.validate_launch(offer)['engine'], 'claude')
        self.auth_observer.assert_not_called()

    def test_local_source_modes_launch_without_central_home_injection(self):
        from agent_hub_host.native_launch import LOCAL_ROUTES
        for interactive in (False, True):
            with self.subTest(interactive=interactive):
                self.bridge.launcher.config = {'routes': {k: dict(v) for k, v in LOCAL_ROUTES.items()}}
                offer = self.offer()
                offer['session_id'] += '-interactive' if interactive else '-headless'
                offer['operation_id'] += '-interactive' if interactive else '-headless'
                offer['launch']['interactive'] = interactive
                with patch('agent_hub_host.providers.provision', side_effect=AssertionError('central home must not be provisioned')), \
                     patch('agent_hub_host.native_launch.codex_launch_wrapper', return_value=Path('/synthetic/launch-codex.sh')), \
                     patch('agent_hub_host.native_launch.NativeLauncher.codex_exec_readiness', return_value={'wrapper': '/synthetic/launch-codex.sh'}):
                    self.bridge.offer(offer)
                argv, options = next((args, kw) for args, kw in reversed(self.native.calls) if args[1] == 'start')
                child = argv[argv.index('--') + 1:]
                self.assertNotIn('CODEX_HOME=', ' '.join(argv))
                self.assertNotIn('CLAUDE_CONFIG_DIR=', ' '.join(argv))
                self.assertNotIn('HUB2_LAUNCH_CONTEXT', options['env'])
                if interactive:
                    self.assertEqual(child[0], '/synthetic/launch-codex.sh')
                    self.assertNotIn('exec', child)
                else:
                    # Local headless Codex uses the native login through the wrapper,
                    # never the legacy managed profile home (exit-75 regression).
                    self.assertEqual(child[0], '/synthetic/launch-codex.sh')
                    self.assertIn('exec', child)
                    self.assertNotIn('--profile', child)
                    self.assertNotIn('hub-shared-codex', ' '.join(argv))

    def test_existing_journal_schema_adds_persistent_runtime_deadline(self):
        path=self.root/'legacy-journal.sqlite'
        db=sqlite3.connect(path)
        db.execute("CREATE TABLE launches(operation_id TEXT PRIMARY KEY,session_id TEXT UNIQUE NOT NULL,epoch INTEGER NOT NULL,digest TEXT NOT NULL,workspace TEXT NOT NULL,tag TEXT NOT NULL,native_id TEXT,state TEXT NOT NULL,interactive INTEGER NOT NULL DEFAULT 0)")
        db.close()
        migrated=Journal(path)
        try:
            columns={row[1] for row in migrated.db.execute('PRAGMA table_info(launches)')}
            self.assertIn('runtime_deadline',columns)
            self.assertIn('workspace_repair_digest',columns)
        finally:
            migrated.db.close()

    def test_provider_refusal_stays_unclaimed_and_later_epoch_replaces_only_unspawned_intent(self):
        offer=self.offer()
        acknowledgements=[]
        with patch('agent_hub_host.providers.provision',side_effect=RuntimeError('provider_access_lifetime_insufficient')):
            with self.assertRaises(RuntimeError):
                self.bridge.offer(offer,lambda *args:acknowledgements.append(args))
        self.assertFalse(acknowledgements)
        self.assertFalse(any(path.endswith('/admission') for method,path,body,key in self.client.calls))
        self.assertFalse(any(argv[1]=='start' for argv,_ in self.native.calls))
        retried={**offer,'operation_id':offer['operation_id']+'-retry','epoch':offer['epoch']+1}
        self.bridge.offer(retried)
        row=self.journal.db.execute('SELECT * FROM launches').fetchone()
        self.assertEqual((row['operation_id'],row['epoch'],row['state']),(retried['operation_id'],retried['epoch'],'running'))
        self.assertEqual(sum(argv[1]=='start' for argv,_ in self.native.calls),1)

    def failed_native(self,exit_code=None,wrong_tag=False):
        identity='11111111-1111-4111-8111-111111111111'
        def launch(task,specification):
            specification['before_native_dispatch']()
            self.native.process={'id':identity,'tag':'foreign' if wrong_tag else 'task-'+task,'workspace':str(self.root),
                                 'phase':'running' if exit_code is None else 'exited','containment_empty':exit_code is not None}
            if exit_code is not None:self.native.process['exit']={'code':exit_code}
            raise RuntimeError('maintained_launcher_receipt_unverified')
        self.bridge.launcher.launch=launch
        self.bridge.launcher.aborted_identity=lambda task,workspace,attempt=None:identity
        with self.assertRaisesRegex(RuntimeError,'maintained_launcher_receipt_unverified'):
            self.bridge.offer(self.offer())
        return identity

    def test_unverified_native_result_aborts_only_owned_process_and_replays_exit_proof(self):
        identity=self.failed_native()
        self.bridge.reconcile()
        self.assertEqual(self.native.process['phase'],'exited')
        row=self.journal.db.execute('SELECT * FROM outbox').fetchone()
        body=json.loads(row['payload'])
        self.assertTrue(body['launch_failed'])
        self.assertEqual(body['native_id'],identity)
        self.assertEqual(body['exit_code'],143)
        self.assertTrue(body['evidence']['containment_empty'])
        self.assertFalse(any('/started' in item['path'] for item in self.journal.db.execute('SELECT * FROM outbox')))
        self.client.fail=True
        with self.assertRaises(ApiError):self.journal.flush(self.client)
        self.client.fail=False
        self.journal.flush(self.client)
        self.assertEqual(self.client.calls[-1][2],body)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())

    def test_expired_unbound_dispatch_recovers_only_the_exact_attempt_and_releases_after_exit(self):
        recovery = self.bridge.launcher.aborted_identity
        identity = self.failed_native()
        self.bridge.launcher.aborted_identity = recovery
        with self.journal.db as db:
            db.execute("UPDATE launches SET state='expired_unconfirmed',runtime_deadline=?",
                       (int(time.time()*1000)-1000,))
        row = self.journal.db.execute('SELECT * FROM launches').fetchone()
        self.native.process['labels'] = {'hub.attempt': 'foreign'}
        self.bridge.reconcile()
        self.assertEqual(self.native.process['phase'], 'running')
        self.assertIsNone(self.journal.db.execute('SELECT native_id FROM launches').fetchone()[0])
        self.assertEqual(len(self.reservations()), 1)

        self.native.process['labels']['hub.attempt'] = self.bridge.attempt_label(
            row['session_id'], row['operation_id'], row['epoch'])
        self.bridge.reconcile()
        self.assertEqual(self.native.process['phase'], 'exited')
        self.assertEqual(tuple(self.journal.db.execute('SELECT state,native_id FROM launches').fetchone()),
                         ('exited', identity))
        self.assertEqual(self.reservations(), [])
        receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertTrue(receipt['launch_failed'])
        self.assertTrue(receipt['native_exit_confirmed'])

    def test_reconcile_bounds_exiting_descendants_then_requires_empty_retirement(self):
        self.bridge.offer(self.offer())
        self.native.process.update(phase='exiting', containment_empty=False)
        # Model a leader that exited while a descendant still owns its scope.
        self.bridge.reconcile()
        self.assertFalse(any(args[1] == 'kill' for args, _ in self.native.calls))
        with self.journal.db as db:
            db.execute('UPDATE exiting_windows SET observed_at=observed_at-60000')
        self.bridge.reconcile()
        self.assertTrue(any(args[1] == 'kill' for args, _ in self.native.calls))
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')
        self.bridge.reconcile()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'exited')
        payload = json.loads(self.journal.db.execute("SELECT payload FROM outbox WHERE key LIKE 'finish:%'").fetchone()[0])
        self.assertTrue(payload['native_exit_confirmed'])
        self.assertTrue(payload['evidence']['containment_empty'])

    def test_reconcile_reports_bound_deleted_workspace_retirement(self):
        self.bridge.offer(self.offer())
        with self.journal.db:
            self.journal.db.execute("DELETE FROM outbox")
        row = self.journal.db.execute("SELECT * FROM launches").fetchone()
        workspace = Path(row["workspace"])
        # Keep the journal and retired registry in their original private root.
        missing = workspace / "deleted-worktree"
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET workspace=?", (str(missing),))
        state_dir = self.root / "native-state"
        retired = state_dir / "retired-sessions" / row["native_id"].lower()
        retired.mkdir(parents=True)
        self.bridge.launcher.state_dir = state_dir
        exit_info = {"code": 0, "signal": None, "exited_at_ms": row["runtime_deadline"] - 1}
        tombstone = {"id": row["native_id"], "tag": row["tag"], "workspace": str(missing) + " (deleted)",
                     "cause": "finished", "exit": exit_info, "containment_empty": True}
        self.native.process = None  # Active registry entry has already been removed.
        for recreated in (False, True):
            with self.subTest(recreated=recreated):
                if recreated:
                    missing.mkdir()
                    with self.journal.db:
                        self.journal.db.execute("DELETE FROM outbox")
                        self.journal.db.execute("UPDATE launches SET state='running',runtime_deadline=NULL")
                    tombstone.update(deadline_ms=row["runtime_deadline"], deadline_exceeded=False)
                (retired / "tombstone.json").write_text(json.dumps(tombstone))
                self.native.calls.clear()
                self.bridge.reconcile()
                self.bridge.reconcile()
                commands = [argv[1] for argv, _ in self.native.calls]
                self.assertEqual(commands, ["status"] if recreated else [])
                self.assertEqual(self.journal.db.execute("SELECT state FROM launches").fetchone()[0], "exited")
                receipts = self.journal.db.execute("SELECT path,payload FROM outbox").fetchall()
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]["path"], "/api/sessions/" + row["session_id"] + "/finish")
                payload = json.loads(receipts[0]["payload"])
                self.assertEqual(payload["operation_id"], row["operation_id"])
                self.assertEqual(payload["epoch"], row["epoch"])
                self.assertEqual(payload["native_id"], row["native_id"])
                self.assertTrue(payload["native_exit_confirmed"])
                self.assertEqual(payload["evidence"]["source"], "aplexer_retirement")
                self.assertEqual(payload["evidence"]["native_identity"]["workspace"], str(missing))
                self.assertEqual(payload["evidence"]["native_exit"], exit_info)
                self.assertEqual(payload["evidence"]["native_deadline"],
                                 {"deadline_ms": row["runtime_deadline"], "exceeded": False})

    def origin_retirement_fixture(self):
        self.bridge.offer(self.offer(session_id='11111111-2222-4333-8444-555555555555'))
        row = self.journal.db.execute("SELECT * FROM launches").fetchone()
        manifest = json.loads((Path(row['workspace']) / '.local' / ('launch-hub2-' + row['session_id'] + '.json')).read_text())
        state = self.root / 'origin-native-state'
        retired = state / 'retired-sessions' / row['native_id']
        retired.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Model a terminal instant not earlier than the fractional host manifest.
        now = max(int(time.time()*1000), math.ceil(manifest['native_started_at']*1000))
        (retired / 'tombstone.json').write_text(json.dumps({'id': row['native_id'], 'tag': row['tag'],
            'workspace': str(self.root / 'different-cwd'), 'created_at_ms': manifest['created_at_ms'],
            'cause': 'finished', 'containment_empty': True, 'finished_at_ms': now,
            'exit': {'code': 127, 'signal': None, 'exited_at_ms': now}}))
        (retired / 'tombstone.json').chmod(0o600)
        self.bridge.launcher.state_dir = state
        self.native.process = None
        with self.journal.db:
            self.journal.db.execute('DELETE FROM outbox')
            # Fixture journal surgery removes the settled launch row; its
            # admission reservation goes with it exactly as a release would.
            self.journal.db.execute('DELETE FROM resource_reservations')
        self.native.calls.clear()
        return row, manifest, retired

    def test_origin_retirement_same_millisecond_fixture_preserves_ordering_guard(self):
        # Native receipts use integer milliseconds; the host manifest uses
        # fractional seconds. No real sleep is needed to model ordered evidence.
        with patch.object(time, 'time', return_value=1794600000.0005):
            row, manifest, retired = self.origin_retirement_fixture()
            expected = dict(row)
            proof = self.bridge.launcher.retired_origin(row['native_id'], expected)
            self.assertIsNotNone(proof)
            self.assertEqual(proof['exit']['code'], 127)
            tombstone_path = retired / 'tombstone.json'
            tombstone = json.loads(tombstone_path.read_text())
            # Genuine before-start evidence must still be rejected.
            tombstone['exit']['exited_at_ms'] = math.floor(manifest['native_started_at']*1000)
            tombstone_path.write_text(json.dumps(tombstone))
            self.assertIsNone(self.bridge.launcher.retired_origin(row['native_id'], expected))

    def test_reconcile_origin_retirement_preserves_failed_exit_without_native_effects(self):
        row, manifest, retired = self.origin_retirement_fixture()
        self.bridge.reconcile()
        self.bridge.reconcile()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'exited')
        self.assertEqual([args[1] for args, _ in self.native.calls], ['status'])
        payload = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertEqual(payload['exit_code'], 127)
        self.assertEqual(payload['operation_id'], row['operation_id'])
        self.assertEqual(payload['epoch'], row['epoch'])
        self.assertEqual(payload['evidence']['native_identity']['workspace'], row['workspace'])
        self.assertEqual(payload['evidence']['retirement_origin']['observed_workspace'], str(self.root / 'different-cwd'))
        self.assertEqual(payload['evidence']['retirement_origin']['created_at_ms'], manifest['created_at_ms'])

    def test_expired_unconfirmed_reconciles_one_verified_late_exit_without_signals(self):
        row, _, _ = self.origin_retirement_fixture()
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET state='expired_unconfirmed'")
        self.bridge.reconcile()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'exited')
        receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertIs(receipt['native_exit_confirmed'], True)
        self.assertIs(receipt['evidence']['containment_empty'], True)
        self.assertEqual((receipt['operation_id'], receipt['epoch'], receipt['native_id']),
                         (row['operation_id'], row['epoch'], row['native_id']))
        self.assertEqual([args[1] for args, _ in self.native.calls], ['status'])
        self.journal.db.close()
        self.journal = Journal(self.root / 'private/journal.sqlite')
        restarted = Bridge(self.client, self.journal, [self.root], ['codex'],
                           executable=os.sys.executable, runner=self.native)
        self.native.calls.clear()
        restarted.reconcile()
        self.assertFalse(self.native.calls)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 1)

    def test_expired_unconfirmed_never_signals_live_or_conflicting_binding(self):
        from agent_hub_host.launch_reaper import observation_thread

        self.bridge.offer(self.offer())
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET state='expired_unconfirmed',runtime_deadline=1")
            self.journal.db.execute("DELETE FROM outbox")
        self.native.calls.clear()
        self.native.process.update(phase='exiting', containment_empty=False)
        self.bridge.reconcile()
        with self.journal.db:
            self.journal.db.execute('UPDATE exiting_windows SET observed_at=1')
        self.bridge.reconcile()
        renamed = self.root / 'renamed'
        renamed.mkdir()
        self.native.process.update(workspace=str(renamed), phase='exited', containment_empty=True,
                                   exit={'code': 0})
        self.bridge.reconcile()
        census = observation_thread(self.bridge)
        if census is not None:
            census.join(10)
            self.assertFalse(census.is_alive())
        # Both the registry census and status probes are read-only.
        commands = [args[1] for args, _ in self.native.calls]
        self.assertEqual(set(commands), {'status', 'list'})
        self.assertGreaterEqual(commands.count('status'), 2)
        self.assertTrue(self.journal.db.execute('SELECT 1 FROM resource_reservations').fetchone())
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM exiting_windows').fetchone())
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'expired_unconfirmed')
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())

    def test_origin_retirement_restart_keeps_one_durable_failed_finish(self):
        row, _, _ = self.origin_retirement_fixture()
        self.bridge.reconcile()
        self.journal.db.close()
        self.journal = Journal(self.root / 'private/journal.sqlite')
        restarted = Bridge(self.client, self.journal, [self.root], ['codex'],
                           executable=os.sys.executable, runner=self.native)
        self.native.calls.clear()
        restarted.reconcile()
        self.assertEqual(self.native.calls, [])
        receipts = self.journal.db.execute('SELECT payload FROM outbox').fetchall()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0][0])['exit_code'], 127)

    def test_origin_retirement_oversized_finish_stays_unresolved(self):
        self.origin_retirement_fixture()
        original = self.bridge.launcher.retired_origin
        def enlarged(*args):
            result = original(*args)
            result['retirement_origin']['observed_workspace'] = '/' + 'x'*8192
            return result
        with patch.object(self.bridge.launcher, 'retired_origin', side_effect=enlarged):
            self.bridge.reconcile()
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')

    def test_origin_retirement_duplicate_native_journal_binding_is_unresolved(self):
        row, _, _ = self.origin_retirement_fixture()
        duplicate = dict(row, session_id='other-session', operation_id='other-operation')
        columns = list(duplicate)
        with self.journal.db:
            self.journal.db.execute('INSERT INTO launches ('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+')',
                                    [duplicate[key] for key in columns])
        self.bridge.reconcile()
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual({v[0] for v in self.journal.db.execute('SELECT state FROM launches')}, {'running'})
        self.assertFalse(any(args[1] in ('kill','send','start') for args, _ in self.native.calls))

    def test_origin_retirement_rechecks_attempt_after_evidence_read(self):
        for field, value in [('epoch', 232), ('digest', 'f'*64), ('native_id', '00000000-0000-4000-8000-000000000000')]:
            with self.subTest(field=field):
                if self.journal.db.execute('SELECT 1 FROM launches').fetchone():
                    with self.journal.db:
                        self.journal.db.execute('DELETE FROM launches')
                self.native.process = None
                row, _, _ = self.origin_retirement_fixture()
                original = self.bridge.launcher.retired_origin
                def changed(*args):
                    result = original(*args)
                    with self.journal.db:
                        self.journal.db.execute('UPDATE launches SET '+field+'=?', (value,))
                    return result
                with patch.object(self.bridge.launcher, 'retired_origin', side_effect=changed):
                    self.bridge.reconcile()
                self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
                self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')

    def test_origin_retirement_never_overrides_conflicting_live_identity(self):
        row, _, _ = self.origin_retirement_fixture()
        self.native.process = {'id': row['native_id'], 'tag': row['tag'], 'workspace': str(self.root/'foreign'), 'phase': 'running'}
        with patch.object(self.bridge.launcher, 'retired_origin', side_effect=AssertionError('must not qualify a live conflict')):
            self.bridge.reconcile()
            with self.assertRaisesRegex(RuntimeError, 'native_identity_mismatch'):
                self.bridge.lookup(row['native_id'], row)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual([args[1] for args, _ in self.native.calls], ['status', 'status', 'status'])

    def test_missing_workspace_without_bound_retirement_remains_unresolved(self):
        self.bridge.offer(self.offer())
        with self.journal.db:
            self.journal.db.execute("DELETE FROM outbox")
            self.journal.db.execute("UPDATE launches SET workspace=?,state='aborting'",
                                    (str(self.root / "deleted-worktree"),))
        self.native.calls.clear()
        self.bridge.launcher.state_dir = self.root / "empty-native-state"
        self.bridge.reconcile()
        # Missing origin still permits one bounded, read-only UUID query; it
        # never authorizes a kill or a finish of a conflicting live session.
        self.assertEqual([args[1] for args, _ in self.native.calls], ['status'])
        self.assertEqual(self.journal.db.execute("SELECT state FROM launches").fetchone()[0], "aborting")
        self.assertFalse(self.journal.db.execute("SELECT 1 FROM outbox").fetchone())

    def test_zero_native_exit_still_reports_failed_launch_without_fabricating_exit(self):
        self.failed_native(exit_code=0)
        self.bridge.reconcile()
        body=json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertTrue(body['launch_failed'])
        self.assertEqual(body['exit_code'],0)
        self.assertEqual(body['evidence']['native_exit']['code'],0)

    def test_real_signal_termination_preserves_raw_evidence_and_negative_returncode(self):
        self.failed_native(exit_code=0)
        raw={'code':None,'signal':1,'exited_at_ms':int(time.time()*1000)}
        self.native.process['exit']=raw
        self.bridge.reconcile()
        body=json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertEqual(body['exit_code'],-1)
        self.assertEqual(body['evidence']['native_exit'],raw)
        self.assertIsNone(body['evidence']['native_exit']['code'])
        self.assertTrue(body['launch_failed'])

    def test_genuine_windows_signed_exit_is_preserved(self):
        self.failed_native(exit_code=-1073741510)
        self.bridge.reconcile()
        body=json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertEqual(body['exit_code'],-1073741510)
        self.assertEqual(body['evidence']['native_exit']['code'],-1073741510)

    def test_unknown_or_contradictory_native_exit_remains_fenced(self):
        self.failed_native(exit_code=0)
        cases=[{'code':None,'signal':0},{'code':None,'signal':128},
               {'code':None,'signal':True},{'signal':1},{'code':0,'signal':1},
               {'code':None,'signal':None},{'code':False,'signal':None}]
        for raw in cases:
            with self.subTest(raw=raw):
                self.native.process['exit']=raw
                self.bridge.reconcile()
                self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
                self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0],'aborting')

    def test_unverified_foreign_identity_is_never_killed_or_reported_finished(self):
        self.failed_native(wrong_tag=True)
        self.bridge.reconcile()
        row=self.journal.db.execute('SELECT * FROM launches').fetchone()
        with self.assertRaisesRegex(RuntimeError,'native_identity_mismatch'):
            self.bridge.resolve_launch_native(row)
        self.assertFalse(any('kill' in argv for argv,options in self.native.calls))
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())

    def test_scoped_context_is_private_before_spawn_without_metadata_token_leak(self):
        with patch.dict(os.environ,{'HUB2_TOKEN':'host-human-token','HUB2_SERVER':'https://host-secret.invalid'}):
            self.bridge.offer(self.offer())
        context=next((self.root/'.local/hub2-contexts').glob('*.json'))
        value=json.loads(context.read_text())
        self.assertEqual(value['worker']['intake_id'],'intake-1')
        self.assertEqual(value['worker']['actor'],'session:session-1')
        for args,options in self.native.calls:
            self.assertNotIn(value['token'],str(args))
            self.assertNotIn('host-human-token',str(options.get('env',{})))
        native_start=next(opt for arg,opt in self.native.calls if arg[1]=='start')
        self.assertNotIn('HUB2_TOKEN',native_start['env'])
        self.assertNotIn('HUB2_SERVER',native_start['env'])
        if os.name!='nt':self.assertEqual(context.stat().st_mode&0o777,0o600)

    def test_uncertain_scoped_issue_does_not_spawn_and_replays_same_fence(self):
        original=self.client.request
        failed=[False]
        def request(method,path,body=None,key=None):
            reply=original(method,path,body,key)
            if path.endswith('/credentials') and not failed[0]:failed[0]=True;raise ApiError('lost_response')
            return reply
        self.client.request=request
        with self.assertRaises(ApiError):self.bridge.offer(self.offer())
        self.assertFalse(any(args[1]=='start' for args,_ in self.native.calls))
        self.bridge.offer(self.offer())
        self.assertEqual(sum(args[1]=='start' for args,_ in self.native.calls),1)

    def offer(self, **changes):
        offer = {"operation_id": "operation-1", "session_id": "session-1", "epoch": 1,
                 'intake_id':'intake-1','project_id':'org/repo',
                 "expires_at": time.time() * 1000 + 60000,
                 "launch": {"purpose": "review", "workspace": str(self.root), "engine": "codex", "model": "test-model",
                                 "prompt": "Print hello; $(do not interpret as shell)", "interactive": False}}
        offer.update(changes)
        return offer

    def test_duplicate_offer_reconnect_launches_exactly_once(self):
        self.bridge.offer(self.offer())
        self.bridge.offer(self.offer())
        starts = [call for call, _ in self.native.calls if call[1]=='start']
        self.assertEqual(len(starts), 1)
        self.assertIn("start", starts[0])
        self.assertEqual(" ".join(starts[0]).count("Print hello; $(do not interpret as shell)"), 1)
        self.assertFalse(any(call[1] == "send" for call, _ in self.native.calls))
        self.assertEqual(len(self.journal.db.execute("SELECT * FROM outbox").fetchall()), 1)

    def test_central_host_launches_pgx_without_provisioning_a_provider_home(self):
        self.bridge.engines.add('pgx')
        self.bridge.launcher.config['routes']['pgx'] = {'provider': 'pgx'}
        self.bridge.launcher.capabilities = lambda: {'pgx': {'headless', 'interactive'}}

        with patch('agent_hub_host.providers.provision') as provision:
            for mode in ('headless', 'interactive'):
                with self.subTest(mode=mode):
                    offer = self.offer(operation_id=f'operation-{mode}', session_id=f'session-{mode}',
                                       account_id='pgx')
                    offer['launch'].update(engine='pgx', model=native_launch.PGX_MODEL,
                                           interactive=mode == 'interactive')
                    self.bridge.offer(offer)
                    start = [args for args, _ in self.native.calls if args[1] == 'start'][-1]
                    boundary = start.index('--')
                    child = start[boundary + 1:]
                    self.assertIn(native_launch.PGX_MODEL, child)
                    self.assertIn('mini' if mode == 'interactive' else 'run', child)
                    config_arg = next(arg for arg in start[:boundary] if arg.startswith('OPENCODE_CONFIG_CONTENT='))
                    provider = json.loads(config_arg.split('=', 1)[1])['provider']['pgx']
                    self.assertEqual(provider['options']['baseURL'], native_launch.PGX_ENDPOINT_BASE_URL)
                    self.assertIn('glm-5.3-flash', provider['models'])
                    if mode == 'interactive':
                        self.assertEqual(start[start.index('--engine') + 1], 'opencode')
            provision.assert_not_called()

    def test_lost_offer_ack_recovers_only_a_matching_committed_claim(self):
        workspace = self.root / 'relay'
        workspace.mkdir()
        offer = self.offer()
        offer['launch']['workspace'] = 'relay'
        binding = {'version': 1, 'requested_workspace': 'relay', 'resolved_workspace': str(workspace.resolve())}
        match = {'id': offer['session_id'], 'operation_id': offer['operation_id'], 'epoch': offer['epoch'],
                 'state': 'claimed', 'claim_confirmed': True, 'workspace_binding': binding}
        real_request = self.bridge.client.request

        def interrupted(*args):
            raise OfferAcknowledgementInterrupted('websocket_send_unavailable')

        def status_request(method, path, *args, **kwargs):
            if (method, path) == ('GET', '/api/sessions/session-1?claim_status=1'):
                return {'session': observed}
            return real_request(method, path, *args, **kwargs)

        with patch.object(self.bridge.client, 'request', side_effect=status_request) as request:
            for mismatch in ({'state': 'offered'}, {'state': 'running'}, {'epoch': 2},
                             {'operation_id': 'other'}, {'workspace_binding': None}, {'claim_confirmed': False}):
                observed = {**match, **mismatch}
                with self.assertRaises(OfferAcknowledgementInterrupted):
                    self.bridge.offer(offer, interrupted)
                self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'pending_admission')
                self.assertFalse(any(call[1] == 'start' for call, _ in self.native.calls))
            observed = match
            self.bridge.offer(offer, interrupted)
            request.assert_any_call('GET', '/api/sessions/session-1?claim_status=1', timeout=5)
        self.bridge.offer(offer)
        self.assertEqual(sum(call[1] == 'start' for call, _ in self.native.calls), 1)

    def test_registered_workspace_label_resolves_and_launches_native_process(self):
        workspace = self.root / "relay"
        workspace.mkdir()
        offer = self.offer()
        offer["launch"]["workspace"] = "relay"
        self.bridge.offer(offer)
        row = self.journal.db.execute("SELECT * FROM launches WHERE session_id=?", (offer["session_id"],)).fetchone()
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["native_id"], self.native.process["id"])
        self.assertEqual(row["workspace"], str(workspace.resolve()))
        self.assertEqual(self.native.process["workspace"], str(workspace.resolve()))
        self.assertTrue(any(call[1] == "start" for call, _ in self.native.calls))

    def test_label_resolution_is_bound_in_existing_ack_before_native_dispatch(self):
        workspace = self.root / 'relay'
        workspace.mkdir()
        offer = self.offer()
        offer['launch']['workspace'] = 'relay'
        acknowledgements = []
        def acknowledge(*args):
            self.assertFalse(any(call[1] == 'start' for call, _ in self.native.calls))
            row = self.journal.db.execute('SELECT * FROM launches').fetchone()
            self.assertEqual(row['workspace'], str(workspace.resolve()))
            acknowledgements.append(args)
        self.bridge.offer(offer, acknowledge)
        self.assertEqual(acknowledgements, [('session-1', 1, {
            'version': 1, 'requested_workspace': 'relay',
            'resolved_workspace': str(workspace.resolve())})])

    def test_label_reconnect_keeps_same_binding_and_root_change_cannot_rebind(self):
        workspace = self.root / 'relay'
        workspace.mkdir()
        offer = self.offer()
        offer['launch']['workspace'] = 'relay'
        acknowledgements = []
        self.bridge.offer(offer, lambda *args: acknowledgements.append(args))
        self.bridge.offer(offer, lambda *args: acknowledgements.append(args))
        self.assertEqual(acknowledgements[0], acknowledgements[1])
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 1)
        replacement = self.root / 'other-root'
        (replacement / 'relay').mkdir(parents=True)
        self.bridge.roots = [replacement]
        with self.assertRaisesRegex(ValueError, 'offer_fence_conflict'):
            self.bridge.offer(offer, lambda *args: acknowledgements.append(args))
        self.assertEqual(len(acknowledgements), 2)

    def test_old_absolute_ack_arity_and_qualified_samefile_evidence_spelling_are_preserved(self):
        acknowledgements = []
        self.bridge.offer(self.offer(), lambda *args: acknowledgements.append(args))
        self.assertEqual(acknowledgements, [('session-1', 1)])
        if os.name == 'nt':
            alias = str(self.root).swapcase()
        else:
            link = self.root / 'same-directory-alias'
            link.symlink_to(self.root, target_is_directory=True)
            alias = str(link)
        self.native.process.update(workspace=alias, phase='exited', containment_empty=True,
                                   exit={'code': 0, 'exited_at_ms': int(time.time()*1000)})
        self.bridge.launcher.finalize = lambda *args: 'finished'
        self.bridge.reconcile()
        payload = json.loads(self.journal.db.execute("SELECT payload FROM outbox WHERE path LIKE '%/finish'").fetchone()['payload'])
        self.assertEqual(payload['evidence']['native_identity']['workspace'], str(self.root.resolve()))
        self.assertEqual(payload['native_id'], self.native.process['id'])

    def test_ack_unicode_encoding_fits_real_socket_utf16_limit_without_ascii_expansion(self):
        for workspace in ('/' + '\u754c' * 1023, 'C:\\' + '\U0001f642' * 510):
            binding = {'version': 1, 'requested_workspace': 'relay', 'resolved_workspace': workspace}
            frame = offer_ack_frame('session-1', 1, binding)
            self.assertEqual(json.loads(frame)['workspace_binding'], binding)
            self.assertLessEqual(len(frame.encode('utf-16-le')) // 2, 8192)
            self.assertLessEqual(len(frame.encode('utf-8')), 8192)
            self.assertNotIn('\\u754c', frame)

    def legacy_label_finished(self, epoch=3):
        workspace = self.root / 'relay'
        workspace.mkdir(exist_ok=True)
        offer = self.offer(epoch=epoch)
        offer['launch']['workspace'] = 'relay'
        self.bridge.offer(offer)
        self.journal.flush(self.client)
        self.native.process.update(phase='exited', containment_empty=True,
                                   exit={'code': 0, 'exited_at_ms': int(time.time()*1000)})
        self.bridge.reconcile()
        receipt = self.journal.db.execute("SELECT * FROM outbox WHERE key='finish:operation-1'").fetchone()
        recovery = {**offer, 'claimed': True, 'expires_at': None,
                    'recovery_native_id': self.native.process['id']}
        return recovery, dict(receipt)

    def test_exited_label_repair_reaches_pending_and_deadletter_via_dispatch_and_drain_once(self):
        recovery, receipt = self.legacy_label_finished()
        acknowledged, delivered = [], []
        original = self.client.request
        def request(method, path, body=None, key=None):
            if path == '/api/offers':
                return {'offers': [recovery]}
            if path.endswith('/finish'):
                delivered.append((json.dumps(body, sort_keys=True, separators=(',', ':')), key))
                if not acknowledged:
                    raise ApiError('old label comparison', status=409, code='unqualified_native_exit_evidence')
            return original(method, path, body, key)
        self.client.request = request
        with self.assertLogs('agent_hub_host.agent', level='ERROR'):
            self.journal.flush(self.client)
        prior_native_calls = list(self.native.calls)
        def acknowledge(*args):
            acknowledged.append(args)
            return True
        # The actual polling upgrade route, not an otherwise unreachable direct offer.
        self.bridge.drain(acknowledge)
        self.assertEqual(len(acknowledged), 1)
        self.assertEqual(acknowledged[0][2]['requested_workspace'], 'relay')
        self.assertEqual(delivered, [(receipt['payload'], receipt['key'])] * 2)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual(self.native.calls, prior_native_calls)
        # Retain the exact stale server offer across a process restart. Repair
        # must not recreate a receipt that has already been retried/delivered.
        path = self.journal.path
        self.journal.db.close()
        self.journal = Journal(path)
        self.bridge.journal = self.journal
        self.bridge.drain(acknowledge)
        self.assertEqual(len(delivered), 2)
        self.assertEqual(self.native.calls, prior_native_calls)

    def test_exited_label_never_acknowledges_a_different_epoch_or_native(self):
        recovery, _ = self.legacy_label_finished()
        acknowledged = []
        for changed in ({'epoch': 2}, {'epoch': 4},
                        {'epoch': 4, 'claimed': False, 'expires_at': time.time()*1000+60000, 'recovery_native_id': None},
                        {'recovery_native_id': '99999999-2222-4333-8444-555555555555'}):
            with self.subTest(changed=changed), self.assertRaises((ValueError, RuntimeError)):
                candidate = {**recovery, **changed}
                if candidate.get('recovery_native_id') is None:
                    candidate.pop('recovery_native_id', None)
                self.bridge.offer(candidate, lambda *args: acknowledged.append(args))
        self.assertFalse(acknowledged)

    def test_pending_exited_label_repair_keeps_frozen_body_and_unrelated_deadletters(self):
        recovery, receipt = self.legacy_label_finished()
        unrelated = ('other-finish', '/api/sessions/foreign/finish', '{"private":"preserve"}', 409,
                     'unqualified_native_exit_evidence', 1)
        with self.journal.db:
            self.journal.db.execute('INSERT INTO outbox_dead_letters VALUES(?,?,?,?,?,?)', unrelated)
        calls = list(self.native.calls)
        acknowledged = []
        def acknowledge(*args):
            acknowledged.append(args)
            return True
        self.bridge.dispatch({'type': 'session.offer', 'offer': recovery}, None,
                             acknowledge)
        self.assertEqual(len(acknowledged), 1)
        self.assertEqual(dict(self.journal.db.execute('SELECT * FROM outbox').fetchone()), receipt)
        self.assertEqual(tuple(self.journal.db.execute('SELECT * FROM outbox_dead_letters').fetchone()), unrelated)
        self.assertEqual(self.native.calls, calls)

    def test_server_refusal_fails_the_claim_wait_immediately(self):
        acknowledgement = OfferAcknowledgement(None)
        acknowledgement.reject({'type': 'error', 'error': 'invalid_workspace_binding'})
        self.assertEqual(acknowledgement.rejection, 'invalid_workspace_binding')
        with self.assertRaisesRegex(OfferAcknowledgementInterrupted, 'claim_ack_unverified'):
            acknowledgement.wait(60)

    def test_claim_ack_rejection_requests_resync_without_host_launch_error(self):
        offer = self.offer()
        sent = []

        class Socket:
            def send(self, raw):
                sent.append(json.loads(raw))

        def acknowledge(session, epoch, workspace_binding=None):
            acknowledgement = OfferAcknowledgement(workspace_binding)
            acknowledgement.reject({'type': 'error', 'error': 'offer_unavailable'})
            return acknowledgement.wait(0)

        with patch.object(self.bridge.client, 'request', return_value={}):
            result = self.bridge.dispatch({'type': 'session.offer', 'offer': offer}, Socket(), acknowledge)
        self.assertFalse(result)
        self.assertFalse(any(frame.get('type') == 'host.error' for frame in sent))
        self.assertFalse(any(call[1] == 'start' for call, _ in self.native.calls))

    def test_binding_echo_is_required_only_for_historical_repair_not_fresh_starts(self):
        recovery, receipt = self.legacy_label_finished()
        with self.journal.db:
            self.journal.db.execute('INSERT INTO outbox_dead_letters VALUES(?,?,?,?,?,?)',
                                    (receipt['key'], receipt['path'], receipt['payload'], 409, 'unqualified_native_exit_evidence', 1))
            self.journal.db.execute('DELETE FROM outbox')
        binding = {'version': 1, 'requested_workspace': 'relay', 'resolved_workspace': str((self.root/'relay').resolve())}
        calls = list(self.native.calls)
        for echo in (None, {**binding, 'resolved_workspace': '/wrong'}):
            acknowledgement = OfferAcknowledgement(binding)
            acknowledgement.accept({'type': 'ack', 'session_id': recovery['session_id'], 'epoch': recovery['epoch'],
                                    **({'workspace_binding': echo} if echo else {})})
            self.bridge.offer(recovery, lambda *args: acknowledgement.wait(0))
            self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
            self.assertIsNone(self.journal.db.execute('SELECT workspace_repair_digest FROM launches').fetchone()[0])
        acknowledgement = OfferAcknowledgement(binding)
        with self.assertRaisesRegex(RuntimeError, 'claim_ack_unverified'):
            self.bridge.offer(recovery, lambda *args: acknowledgement.wait(0))
        self.assertIsNone(self.journal.db.execute('SELECT workspace_repair_digest FROM launches').fetchone()[0])
        acknowledgement.accept({'workspace_binding': binding})
        self.bridge.offer(recovery, lambda *args: acknowledgement.wait(0))
        self.assertEqual(dict(self.journal.db.execute('SELECT * FROM outbox').fetchone()), receipt)
        self.assertEqual(self.native.calls, calls)
        # An old server's normal claim ACK still admits a fresh launch.
        fresh = self.offer(operation_id='fresh-op', session_id='fresh-session')
        fresh['launch']['workspace'] = 'relay'
        self.bridge.offer(fresh, lambda *args: False)
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 2)

    def test_repair_crash_after_binding_echo_rolls_back_marker_and_retries_after_restart(self):
        recovery, receipt = self.legacy_label_finished()
        with self.journal.db:
            self.journal.db.execute('INSERT INTO outbox_dead_letters VALUES(?,?,?,?,?,?)',
                                    (receipt['key'], receipt['path'], receipt['payload'], 409, 'unqualified_native_exit_evidence', 1))
            self.journal.db.execute('DELETE FROM outbox')
            self.journal.db.execute("CREATE TRIGGER fail_repair_insert BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT,'synthetic crash'); END")
        calls = list(self.native.calls)
        # Actual socket dispatch contains the fault instead of poisoning the host connection.
        frames = []
        class Socket:
            def send(self, text):
                frames.append(json.loads(text))
        with self.assertLogs('agent_hub_host.agent', level='ERROR'):
            self.bridge.dispatch({'type': 'session.offer', 'offer': recovery}, Socket(), lambda *args: True)
        self.assertEqual(frames[-1]['type'], 'host.error')
        self.assertIsNone(self.journal.db.execute('SELECT workspace_repair_digest FROM launches').fetchone()[0])
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        path = self.journal.path
        self.journal.db.close()
        self.journal = Journal(path)
        self.bridge.journal = self.journal
        self.journal.db.execute('DROP TRIGGER fail_repair_insert')
        self.journal.db.commit()
        self.bridge.offer(recovery, lambda *args: True)
        self.assertEqual(dict(self.journal.db.execute('SELECT * FROM outbox').fetchone()), receipt)
        self.assertEqual(self.native.calls, calls)

    def test_recovery_offer_missing_local_identity_never_dispatches_or_acknowledges(self):
        offer = self.offer(claimed=True, expires_at=None)
        offer['recovery_native_id'] = '11111111-2222-4333-8444-555555555555'
        acknowledged = []
        for claimed in (True, False):
            with self.assertRaisesRegex(ValueError, 'native_reconciliation_required'):
                self.bridge.offer({**offer, 'claimed': claimed}, lambda *args: acknowledged.append(args))
        self.assertEqual(self.native.calls, [])
        self.assertFalse(acknowledged)

    def test_unqualified_frozen_exit_and_other_permanent_failures_never_requeue(self):
        recovery, receipt = self.legacy_label_finished()
        original = json.loads(receipt['payload'])
        for field, value in (('epoch', 2), ('native_id', '99999999-2222-4333-8444-555555555555'),
                             ('native_exit_confirmed', False), ('exit_code', True)):
            body = {**original, field: value}
            self.journal.db.execute('UPDATE outbox SET payload=?', (json.dumps(body),))
            self.journal.db.commit()
            called = []
            self.bridge.offer(recovery, lambda *args: called.append(args) or True)
            self.assertFalse(called)
        for field, value in (('containment_empty', False), ('native_identity', {'id': recovery['recovery_native_id'], 'tag': 'foreign', 'workspace': str(self.root/'relay')}),
                             ('native_exit', {'code': 0, 'exited_at_ms': int(time.time()*1000)+60000})):
            body = {**original, 'evidence': {**original['evidence'], field: value}}
            self.journal.db.execute('UPDATE outbox SET payload=?', (json.dumps(body),))
            self.journal.db.commit()
            called = []
            self.bridge.offer(recovery, lambda *args: called.append(args) or True)
            self.assertFalse(called)
        with self.journal.db:
            self.journal.db.execute('DELETE FROM outbox')
            self.journal.db.execute('INSERT INTO outbox_dead_letters VALUES(?,?,?,?,?,?)',
                                    (receipt['key'], receipt['path'], receipt['payload'], 409, 'stale_or_unmatched_finish', 1))
        called = []
        self.bridge.offer(recovery, lambda *args: called.append(args) or True)
        self.assertFalse(called)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        with self.journal.db:
            self.journal.db.execute('DELETE FROM outbox_dead_letters')
            self.journal.db.execute('INSERT INTO outbox VALUES(?,?,?)',
                                    (receipt['key'], receipt['path'], '{"native_exit_confirmed":false,' + receipt['payload'][1:]))
        self.bridge.offer(recovery, lambda *args: called.append(args) or True)
        self.assertFalse(called)

    def test_one_failed_repair_keeps_original_deadletter_and_cannot_loop(self):
        recovery, receipt = self.legacy_label_finished()
        original = (receipt['key'], receipt['path'], receipt['payload'], 409, 'unqualified_native_exit_evidence', 1)
        with self.journal.db:
            self.journal.db.execute('INSERT INTO outbox_dead_letters VALUES(?,?,?,?,?,?)', original)
            self.journal.db.execute('DELETE FROM outbox')
        self.bridge.offer(recovery, lambda *args: True)
        old = self.client.request
        self.client.request = lambda *args, **kwargs: (_ for _ in ()).throw(ApiError('still refused', status=409, code='stale_or_unmatched_finish'))
        with self.assertLogs('agent_hub_host.agent', level='ERROR'):
            self.journal.flush(self.client)
        self.assertEqual(tuple(self.journal.db.execute('SELECT * FROM outbox_dead_letters').fetchone()), original)
        self.bridge.offer(recovery, lambda *args: True)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.client.request = old

    def test_unavailable_workspace_label_fails_with_a_stable_reason(self):
        offer = self.offer()
        offer["launch"]["workspace"] = "missing-repo"
        with self.assertRaisesRegex(ValueError, "workspace_label_unavailable"):
            self.bridge.validate_launch(offer)
        self.assertFalse(any(call[1] == "start" for call, _ in self.native.calls))

    def test_dispatch_attempt_operation_id_preserved_in_receipt(self):
        operation = "d04dedbf-951e-4eaf-a41f-03eeb8514135:0"
        self.bridge.offer(self.offer(operation_id=operation))
        self.assertFalse(any(path.endswith("/admission") for _, path, _, _ in self.client.calls))
        self.journal.flush(self.client)
        self.assertEqual(self.client.calls[-1][2]["operation_id"], operation)

    def test_launcher_cwd_and_pwd_match_assigned_workspace(self):
        self.bridge.offer(self.offer())
        launches = [(call, options) for call, options in self.native.calls if call[1] == "start"]
        self.assertEqual(len(launches), 1)
        for _, options in launches:
            self.assertTrue(Path(options["cwd"]).samefile(self.root))
            self.assertTrue(Path(options["env"]["PWD"]).samefile(self.root))

    def test_expired_stale_changed_spec_and_workspace_escape_refused(self):
        with self.assertRaisesRegex(ValueError, "expired"):
            self.bridge.offer(self.offer(expires_at=0))
        self.bridge.offer(self.offer())
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            self.bridge.offer(self.offer(epoch=2))
        changed = self.offer()
        changed["launch"]["prompt"] = "different"
        with self.assertRaisesRegex(ValueError, "fence_conflict"):
            self.bridge.offer(changed)
        changed = self.offer()
        changed["launch"]["workspace"] = str(self.root.parent)
        with self.assertRaisesRegex(ValueError, "outside_allowlist"):
            self.bridge.offer(changed)

    def test_crash_between_native_start_and_receipt_does_not_relaunch(self):
        offer = self.offer()
        self.bridge.offer(offer)
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET native_id=NULL,state='launching'")
        with self.assertRaisesRegex(RuntimeError, 'native_abort_pending'):
            self.bridge.offer(offer)
        state = self.journal.db.execute("SELECT state FROM launches").fetchone()[0]
        self.assertEqual(state, 'aborting')
        self.assertEqual(sum(call[1] == "start" for call, _ in self.native.calls), 1)

    def test_crash_before_native_launch_remains_uncertain_not_duplicated(self):
        self.bridge.offer(self.offer())
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET native_id=NULL,state='launching'")
        self.native.process = None
        with self.assertRaises(RuntimeError):
            self.bridge.offer(self.offer())
        self.assertEqual(sum(call[1] == "start" for call, _ in self.native.calls), 1)

    def test_adapter_preparation_failure_dispatches_only_the_durable_receipt(self):
        offer = self.offer()
        sent = []
        socket = type("Socket", (), {"send": lambda _, data: sent.append(json.loads(data))})()
        with patch.object(self.bridge.launcher, "launch", side_effect=TypeError("adapter_preparation_failed")):
            self.bridge.dispatch({"type": "session.offer", "offer": offer}, socket, None)
        self.assertEqual(sent, [])
        self.assertEqual(self.native.calls, [])
        receipt = self.journal.db.execute("SELECT payload FROM outbox").fetchone()
        self.assertEqual(json.loads(receipt[0]), {"operation_id": offer["operation_id"], "epoch": offer["epoch"],
                                                "native_id": None, "launch_failed": True, "no_dispatch": True,
                                                "failure_reason": "native_dispatch_not_started",
                                                "detail": "Native launch did not start."})

    def test_preflight_workspace_checks_missing_and_outside_paths(self):
        missing = self.root / "does-not-exist"
        self.assertEqual(
            self.bridge.preflight_workspace(str(missing)),
            {"ok": False, "reason": "workspace_unavailable", "detail": "path does not exist; Hub will not create it"},
        )
        outside = self.root.parent
        self.assertEqual(
            self.bridge.preflight_workspace(str(outside)),
            {"ok": False, "reason": "workspace_outside_allowlist", "detail": "workspace is outside enrolled roots"},
        )
        self.assertEqual(self.bridge.preflight_workspace(str(self.root)), {"ok": True})
        self.assertEqual(self.bridge.preflight_workspace("scratch"), {"ok": True})

    def test_resolve_workspace_supports_scratch_per_session_and_allowlist(self):
        resolved = self.bridge.resolve_workspace("scratch", session_id="sess-research-01")
        self.assertTrue(resolved.is_dir())
        self.assertEqual(resolved, (self.journal.directory / "scratch" / "sess-research-01").resolve())
        self.assertEqual(self.bridge.resolve_workspace(str(resolved)), resolved)
        self.assertEqual(self.bridge.preflight_workspace(str(resolved)), {"ok": True})

    def test_adapter_preparation_throttle_keeps_budget_pause_and_dispatch_proof(self):
        offer = self.offer()
        retry_at = int(time.time() * 1000) + 60000
        error = ApiError("budget throttled", status=429, code="budget_paused", retry_at=retry_at)
        with patch.object(self.bridge.launcher, "launch", side_effect=error):
            with self.assertRaises(ApiError):
                self.bridge.dispatch({"type": "session.offer", "offer": offer}, None, None)
        self.assertEqual(self.bridge.budget_paused_until, retry_at)
        self.assertEqual(self.native.calls, [])
        receipt = self.journal.db.execute("SELECT payload FROM outbox").fetchone()
        self.assertTrue(json.loads(receipt[0])["no_dispatch"])

    def test_missing_maintained_launcher_refuses_before_native_spawn(self):
        self.bridge.launcher.config = {}
        self.assertIsNone(self.bridge.offer(self.offer()))
        self.assertIsNone(self.native.process)
        self.assertTrue(json.loads(self.journal.db.execute("SELECT payload FROM outbox").fetchone()[0])["no_dispatch"])

    def test_accepted_claim_spawns_without_another_admission_rpc(self):
        real_request = self.client.request
        def request(method, path, *args):
            if path.endswith('/admission'):
                raise AssertionError('claim must be sufficient for launch')
            return real_request(method, path, *args)
        self.client.request = request
        self.bridge.offer(self.offer())
        self.assertIsNotNone(self.native.process)

    def test_claimed_reconnect_requires_local_intent_and_does_not_relaunch(self):
        self.bridge.offer(self.offer())
        self.bridge.offer(self.offer(claimed=True, expires_at=None))
        self.assertEqual(sum(call[1] == "start" for call, _ in self.native.calls), 1)
        with self.assertRaisesRegex(ValueError, "local_intent"):
            self.bridge.offer(self.offer(operation_id="unknown-op", session_id="unknown-session", claimed=True, expires_at=None))

    def test_finished_evidence_survives_failed_delivery_and_restart(self):
        self.bridge.offer(self.offer())
        self.native.process.update(phase="exited", exit={"code": 7}, containment_empty=True)
        self.bridge.reconcile()
        self.client.fail = True
        with self.assertRaises(ApiError):
            self.journal.flush(self.client)
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 2)
        path = self.journal.directory / "journal.sqlite"
        self.journal.db.close()
        self.journal = Journal(path)
        self.client.fail = False
        self.journal.flush(self.client)
        finished = self.client.calls[-1][2]
        self.assertEqual(finished["exit_code"], 7)
        self.assertIs(finished["native_exit_confirmed"], True)
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_session_memory_cap_is_reserved_and_reported_for_a_collected_oom_scope(self):
        offer = self.offer()
        offer['launch']['memory_mb'] = 6144
        self.bridge.offer(offer)
        argv = next(args for args, _ in self.native.calls if args[1] == 'start')
        self.assertEqual(argv[argv.index('--memory') + 1], '6144M')
        reservation = self.journal.db.execute('SELECT allowance_bytes FROM resource_reservations').fetchone()
        self.assertEqual(reservation['allowance_bytes'], 6 * 1024**3)

        native_id = self.native.process['id']
        exited_at = int(time.time() * 1000) - 3000
        retired = dict(self.native.process, phase='exited', containment_empty=True, retirement='verified_finished',
                       exit={'code': None, 'signal': 9, 'exited_at_ms': exited_at, 'oom_killed': False})
        self.native.process = None
        with patch.object(self.bridge.launcher, 'retired', return_value=retired), \
                patch.object(self.bridge.launcher, 'finalize', return_value='retired-finished'), \
                patch('agent_hub_host.agent.sys.platform', 'linux'), \
                patch('agent_hub_host.native_launch.systemd_scope_oom', return_value=True) as oom:
            self.bridge.reconcile()
        oom.assert_called_once_with(native_id, exited_at)
        payload = json.loads(self.journal.db.execute("SELECT payload FROM outbox WHERE key LIKE 'finish:%'").fetchone()[0])
        self.assertEqual(payload['exit_code'], -9)
        self.assertEqual(payload['evidence']['source'], 'aplexer_retirement')
        self.assertEqual(payload['evidence']['native_exit'], {
            'code': None, 'signal': 9, 'exited_at_ms': exited_at, 'oom_killed': True,
            'oom_source': 'systemd_scope', 'memory_limit_bytes': 6 * 1024**3,
        })

    def test_sigkill_without_oom_evidence_remains_a_signal_exit(self):
        self.bridge.offer(self.offer())
        self.native.process.update(phase='exited', containment_empty=True,
                                   exit={'code': None, 'signal': 9, 'exited_at_ms': int(time.time()*1000)-3000,
                                         'oom_killed': False})
        with patch('agent_hub_host.native_launch.systemd_scope_oom', return_value=False):
            self.bridge.reconcile()
        payload = json.loads(self.journal.db.execute("SELECT payload FROM outbox WHERE key LIKE 'finish:%'").fetchone()[0])
        self.assertEqual(payload['exit_code'], -9)
        self.assertFalse(payload['evidence']['native_exit']['oom_killed'])
        self.assertNotIn('memory_limit_bytes', payload['evidence']['native_exit'])

    def test_deadline_evidence_keeps_actual_zero_exit_through_durable_replay(self):
        self.bridge.offer(self.offer())
        self.journal.db.execute("UPDATE launches SET runtime_deadline=123456")
        self.native.process.update(phase='exited',exit={'code':0,'exited_at_ms':123456},containment_empty=True)
        self.bridge.reconcile()
        self.client.fail=True
        with self.assertRaises(ApiError):self.journal.flush(self.client)
        self.client.fail=False
        self.journal.flush(self.client)
        finished=self.client.calls[-1][2]
        self.assertEqual(finished['exit_code'],0)
        self.assertEqual(finished['evidence']['native_deadline'],{'deadline_ms':123456,'exceeded':True})
        self.assertTrue(finished['native_exit_confirmed'])

    def test_running_process_is_killed_when_server_deadline_expires(self):
        self.bridge.offer(self.offer())
        deadline=int(time.time()*1000)-1
        self.journal.db.execute("UPDATE launches SET runtime_deadline=?",(deadline,))
        self.bridge.reconcile()
        self.assertTrue(any(args[1]=='kill' and args[2]==self.native.process['id'] for args,_ in self.native.calls))
        finish=json.loads(self.journal.db.execute("SELECT payload FROM outbox WHERE path LIKE '%/finish'").fetchone()[0])
        self.assertEqual(finish['evidence']['native_deadline'],{'deadline_ms':deadline,'exceeded':True})
        self.assertNotIn('launch_failed',finish)

    def test_missing_process_never_counts_as_finished(self):
        self.bridge.offer(self.offer())
        self.native.process = None
        self.bridge.reconcile()
        self.assertFalse(any("finish" in row["path"] for row in self.journal.db.execute("SELECT * FROM outbox")))

    def test_exit_with_live_descendants_never_confirms_completion(self):
        self.bridge.offer(self.offer())
        self.native.process.update(phase="exited", exit={"code": 0}, containment_empty=False)
        self.bridge.reconcile()
        self.assertFalse(any("finish" in row["path"] for row in self.journal.db.execute("SELECT * FROM outbox")))

    def test_mismatched_native_identity_refuses_finish(self):
        self.bridge.offer(self.offer())
        original = dict(self.native.process)
        for field, value in (("id", "other-native"), ("tag", "other-tag"), ("workspace", str(self.root.parent))):
            self.native.process = {**original, field: value, "phase": "exited", "exit": {"code": 0}, "containment_empty": True}
            row=self.journal.db.execute('SELECT * FROM launches').fetchone()
            before=dict(row)
            self.bridge.reconcile()
            self.assertEqual(self.bridge.live_sessions(),[])
            self.assertEqual(dict(self.journal.db.execute('SELECT * FROM launches').fetchone()),before)
            with self.assertRaisesRegex(RuntimeError, "identity"):
                self.bridge.lookup(row['native_id'],row)
        self.assertFalse(any("finish" in row["path"] for row in self.journal.db.execute("SELECT * FROM outbox")))

    def test_command_exactly_once_fenced_and_payload_conflict(self):
        offer = self.offer()
        offer["launch"]["interactive"] = True
        self.bridge.offer(offer)
        command = {"id": "command-1", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"}
        self.assertEqual(self.bridge.command(command), self.bridge.command(command))
        self.assertEqual(sum(call[1] == "send" for call, _ in self.native.calls), 1)
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.bridge.command({**command, "text": "different"})
        with self.assertRaisesRegex(ValueError, "fence"):
            self.bridge.command({**command, "id": "command-2", "epoch": 2})

    def observe(self, frames, **kw):
        import types
        frames = iter(frames)
        def native(*args, **kwargs):
            frame = next(frames)
            if isinstance(frame, Exception):
                raise frame
            return types.SimpleNamespace(stdout=frame)
        with patch.object(self.bridge, 'native', side_effect=native):
            return self.bridge.observe_input_queue('n1', window_seconds=kw.get('window', 0.05), poll_seconds=0.001)

    def test_observe_input_queue_is_tristate_and_never_fails_open(self):
        queued = 'busy\nalt+m to send immediately\nPress up to edit queued messages\n'
        repeat = lambda frame: [frame] * 200
        self.assertEqual(self.observe(['Ready\n', 'Ready\n']), 'clear')
        self.assertEqual(self.observe(repeat(queued)), 'queued')
        # Reviewer repro: empty first frame, then the queued frame, must not be read as clear.
        self.assertEqual(self.observe(['', queued] + repeat(queued)), 'queued')
        # Capture failure, empty frames or one lone clear frame are uncertain, never clear.
        self.assertEqual(self.observe(repeat(OSError('boom'))), 'unknown')
        self.assertEqual(self.observe(repeat('   \n')), 'unknown')
        self.assertEqual(self.observe(['Ready\n', OSError('x')] + repeat(OSError('x'))), 'unknown')
        # A marker between clear frames resets the clear streak.
        self.assertEqual(self.observe(['Ready\n', queued, 'Ready\n'] + repeat(queued)), 'queued')

    def test_flush_queued_input_sends_alt_m_once_and_reobserves(self):
        import types
        for after, expected in (('Ready\n', 'clear'), ('alt+m to send immediately\n', 'queued')):
            calls = []
            def native(*args, **kwargs):
                calls.append(args)
                return types.SimpleNamespace(stdout=after if args[0] == 'capture' else '')
            with patch.object(self.bridge, 'native', side_effect=native), patch.object(
                    type(self.bridge), 'observe_input_queue', return_value=expected):
                self.assertEqual(self.bridge.flush_queued_input('n1'), expected)
            self.assertEqual(calls[0], ('send', 'n1', '--hex', '1b6d'))
        with patch.object(self.bridge, 'native', side_effect=OSError('x')):
            self.assertEqual(self.bridge.flush_queued_input('n1'), 'unknown')

    def interactive_send(self, observations):
        offer = self.offer()
        offer['launch']['interactive'] = True
        self.bridge.offer(offer)
        with patch.object(self.bridge, 'wait_until_ready', return_value=True), \
                patch.object(self.bridge, 'observe_input_queue', side_effect=list(observations)), \
                patch.object(self.bridge, 'flush_queued_input', return_value=observations[-1] if len(observations) > 1 else 'unknown'):
            return self.bridge.command({"id": "send-q", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"})

    def test_command_reports_delivery_only_when_submission_is_observed(self):
        # Command-level regression for the reviewed fail-open (intake 42b42c9b).
        self.assertEqual(self.interactive_send(['clear']), {'delivery': 'native_acknowledged'})

    def test_command_queued_text_is_a_typed_negative_not_delivery(self):
        self.assertEqual(self.interactive_send(['queued', 'queued']),
                         {'error': 'native_input_queued', 'reason': 'native_input_queued'})

    def test_command_flush_that_submits_the_queued_text_is_delivery(self):
        self.assertEqual(self.interactive_send(['queued', 'clear']), {'delivery': 'native_acknowledged'})

    def test_command_unreadable_screen_after_send_is_uncertain_not_delivery(self):
        self.assertEqual(self.interactive_send(['unknown']),
                         {'error': 'command_outcome_uncertain', 'reason': 'command_outcome_uncertain'})

    def test_send_waits_for_the_running_turn_to_finish_before_typing(self):
        import types
        screens = iter(['Working... esc to interrupt\n', 'Working... esc to interrupt\n', 'Ready\n'])
        with patch.object(self.bridge, 'native', side_effect=lambda *a, **k: types.SimpleNamespace(stdout=next(screens))):
            self.assertTrue(self.bridge.wait_until_ready('n1', max_seconds=5, poll_seconds=0.01))
        with patch.object(self.bridge, 'native', return_value=types.SimpleNamespace(stdout='esc to interrupt')):
            self.assertFalse(self.bridge.wait_until_ready('n1', max_seconds=0.05, poll_seconds=0.01))
        with patch.object(self.bridge, 'native', side_effect=OSError('x')):
            self.assertTrue(self.bridge.wait_until_ready('n1', max_seconds=0.05, poll_seconds=0.01))

    def test_headless_send_is_refused_without_native_effect(self):
        self.bridge.offer(self.offer())
        with self.assertRaisesRegex(ValueError, "headless"):
            self.bridge.command({"id": "send-1", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"})
        self.assertFalse(any(call[1] == "send" for call, _ in self.native.calls))

    def test_disconnect_after_command_effect_replays_ack_not_native_effect(self):
        offer = self.offer()
        offer["launch"]["interactive"] = True
        self.bridge.offer(offer)
        self.journal.flush(self.client)
        command = {"id": "command-replay", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"}
        self.bridge.command(command)
        self.client.fail = True
        with self.assertRaises(ApiError):
            self.journal.flush(self.client)
        path = self.journal.directory / "journal.sqlite"
        self.journal.db.close()
        self.journal = Journal(path)
        self.bridge.journal = self.journal
        self.bridge.command(command)
        self.client.fail = False
        self.journal.flush(self.client)
        self.assertEqual(sum(call[1] == "send" for call, _ in self.native.calls), 1)
        self.assertEqual(self.client.calls[-1][1], "/api/sessions/session-1/commands/command-replay/ack")
        self.assertEqual(self.client.calls[-1][2]["epoch"], 1)

    def test_uncertain_command_after_crash_never_blindly_reexecutes(self):
        offer = self.offer()
        offer["launch"]["interactive"] = True
        self.bridge.offer(offer)
        self.journal.flush(self.client)  # Only the fixture's actual launch receipts.
        command = {"id": "uncertain-command", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"}
        # Interrupt after the real fake-native input, before receipt persistence.
        # The original executing transaction must survive; no synthetic ACK row.
        with patch.object(self.bridge,'finish_command',side_effect=RuntimeError('synthetic crash before receipt')):
            with self.assertRaisesRegex(RuntimeError,'synthetic crash before receipt'):
                self.bridge.command(command)
        row=self.journal.db.execute('SELECT * FROM commands WHERE id=?',(command['id'],)).fetchone()
        self.assertEqual(row['state'],'executing');self.assertIsNone(row['result'])
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        self.assertEqual(sum(call[1] == "send" for call, _ in self.native.calls), 1)
        negative={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}
        self.assertEqual(self.bridge.command(command),negative)
        frames=[]
        class Socket:
            def send(inner,value):
                with sqlite3.connect(self.journal.path) as db:
                    self.assertEqual(db.execute('SELECT state FROM commands WHERE id=?',(command['id'],)).fetchone()[0],'done')
                frames.append(json.loads(value))
        for _ in range(2):
            self.bridge.dispatch({'type':'session.command','command':command},Socket(),None)
        self.assertEqual(len(frames),2);self.assertEqual(frames[0],frames[1])
        launch=self.journal.db.execute('SELECT * FROM launches WHERE session_id=?',(command['session_id'],)).fetchone()
        self.assertEqual(frames[0],{'type':'host.error','stage':'host_command','reason':'command_outcome_uncertain',
            'session_id':command['session_id'],'message_id':command['id'],'epoch':command['epoch'],
            'operation_id':launch['operation_id'],'native_id':launch['native_id'],'command_kind':'send','command_state':'done'})
        row=self.journal.db.execute('SELECT * FROM commands WHERE id=?',(command['id'],)).fetchone()
        self.assertEqual(row['state'],'done');self.assertEqual(json.loads(row['result']),negative)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        self.assertEqual(launch['state'],'running');self.assertEqual(launch['native_id'],self.native.process['id'])
        with self.assertRaisesRegex(ValueError,'command_id_conflict'):
            self.bridge.command({**command,'text':'foreign input'})
        self.assertEqual(sum(call[1] == "send" for call, _ in self.native.calls), 1)

    def test_socket_reconnect_replayed_command_executes_once_before_and_after_ack_loss(self):
        class StopServe(BaseException):
            pass
        offer = self.offer()
        offer["launch"]["interactive"] = True
        self.bridge.offer(offer)
        command = {"id": "socket-command", "session_id": "session-1", "epoch": 1, "kind": "send", "text": "hello"}
        self.journal.flush(self.client)
        real_request = self.client.request
        lost_ack = [False]
        def request(method, path, body=None, key=None):
            result = real_request(method, path, body, key)
            if path.endswith("/socket-command/ack") and not lost_ack[0]:
                lost_ack[0] = True
                raise ApiError("response lost after acknowledgement persisted")
            return result
        self.client.request = request
        connections = []
        class Socket:
            def __init__(self, index):
                self.index, self.delivered = index, False
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def recv(self, timeout=None):
                if self.index == 0:
                    raise RuntimeError("disconnect before command delivery")
                if not self.delivered:
                    self.delivered = True
                    return json.dumps({"type": "session.command", "command": command})
                # A lost ack (transient Hub failure) no longer drops the socket:
                # the durable outbox retries it on this same connection.
                self.waits = getattr(self, 'waits', 0) + 1
                if self.waits < 100 and (lost_ack[0] is False or outer.journal.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]):
                    time.sleep(0.05)
                    raise TimeoutError()
                raise StopServe()
            def send(self, text):
                pass
        outer = self
        def socket(_):
            value = Socket(len(connections))
            connections.append(value)
            return value
        self.client.socket, self.client.heartbeat = socket, lambda labels, engines, capabilities, native_sessions=None: None
        with patch("agent_hub_host.agent.time.sleep"), self.assertRaises(StopServe):
            self.bridge.serve("machine-1", [])
        self.assertEqual(len(connections), 2)
        probes = [(call, options) for call, options in self.native.calls if call[1:] == ['send', '--help']]
        business_sends = [(call, options) for call, options in self.native.calls
                          if call[1] == 'send' and call[1:] != ['send', '--help']]
        self.assertEqual(len(business_sends), 1)
        self.assertEqual(len(probes), 1 if os.sys.platform == 'linux' else 0)
        for call, options in probes:
            self.assertEqual(call[1:], ['send', '--help'])
            self.assertIsNone(options.get('input'))
        self.assertEqual(len(self.native.help_snapshots), len(probes))
        for before, after in self.native.help_snapshots:
            self.assertEqual(before, after)
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_bad_application_event_reports_hold_without_dropping_other_work(self):
        sent = []
        class Socket:
            def send(self, value):
                sent.append(json.loads(value))
        self.bridge.dispatch({"type": "session.command", "command": {
            "id": "bad-command", "session_id": "unknown", "epoch": 1, "kind": "stop"}}, Socket(), None)
        self.assertEqual(sent[0]["type"], "host.error")
        self.assertEqual(sent[0]["reason"], "command_fence_conflict")
        self.assertEqual(self.native.calls, [])

    def insert_orphan_launch(self, session="session-orphan", operation="op-orphan:0", epoch=7, state="launching"):
        with self.journal.db:
            self.journal.db.execute(
                "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive) "
                "VALUES(?,?,?,?,?,?,NULL,?,0)",
                (operation, session, epoch, "digest", str(self.root), "task-hub2-" + session, state))

    def test_interrupted_pre_dispatch_emits_one_durable_failure_without_native_exit(self):
        session, operation, epoch = 'session-no-dispatch', 'op-no-dispatch', 7
        self.insert_orphan_launch(session, operation, epoch)
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET native_dispatch_started=0 WHERE operation_id=?", (operation,))
        self.bridge.reconcile()
        self.bridge.reconcile()
        row = self.journal.db.execute("SELECT state,native_id FROM launches WHERE operation_id=?", (operation,)).fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', None))
        receipts = self.journal.db.execute("SELECT key,path,payload FROM outbox").fetchall()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]['key'], f'no-dispatch:{operation}:{epoch}')
        self.assertEqual(receipts[0]['path'], f'/api/sessions/{session}/finish')
        self.assertEqual(json.loads(receipts[0]['payload']), {'operation_id':operation,'epoch':epoch,'native_id':None,
                         'launch_failed':True,'no_dispatch':True})
        self.assertEqual(self.native.calls, [])

    def test_ambiguous_dispatched_attempt_does_not_adopt_a_different_attempt_label(self):
        session, operation, epoch = 'session-attempt-label', 'op-attempt-label', 7
        self.insert_orphan_launch(session, operation, epoch, 'aborting')
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET native_dispatch_started=1 WHERE operation_id=?", (operation,))
        self.native.process = {'id':'11111111-1111-4111-8111-111111111111','tag':'task-hub2-'+session,
                               'workspace':str(self.root),'phase':'running','containment_empty':False,
                               'labels':{'hub.attempt':'previous-attempt'}}
        self.bridge.reconcile()
        row = self.journal.db.execute("SELECT state,native_id FROM launches WHERE operation_id=?", (operation,)).fetchone()
        self.assertEqual(tuple(row), ('aborting', None))
        self.assertFalse(any(args[1]=='kill' for args,_ in self.native.calls))
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],0)

        self.native.process['labels']['hub.attempt'] = self.bridge.attempt_label(session, operation, epoch)
        self.bridge.reconcile()
        row = self.journal.db.execute("SELECT state,native_id FROM launches WHERE operation_id=?", (operation,)).fetchone()
        self.assertEqual(tuple(row), ('exited', self.native.process['id']))
        self.assertTrue(any(args[1:3] == ['kill', self.native.process['id']] for args, _ in self.native.calls))

    def test_stop_without_native_evidence_is_unconfirmed(self):
        for state in ("launching", "aborting", "deadline_stopping"):
            with self.subTest(state=state):
                session = "session-" + state
                operation = "op-" + state
                command_id = "stop-" + state.replace("_", "-")
                self.insert_orphan_launch(session, operation, 7, state)
                result = self.bridge.command({"id": command_id, "session_id": session, "epoch": 7, "kind": "stop"})
                self.assertEqual(result, {"stopped": False, "error": "stop_unconfirmed",
                                          "reason": "stop_unconfirmed", "stage": "host_stop",
                                          "native_control_stage":"stop_status", "native_control_error":"unavailable"})
                self.assertFalse(any(args[1] == "kill" for args, _ in self.native.calls))
                self.journal.flush(self.client)
                self.assertIn(("POST", f"/api/sessions/{session}/commands/{command_id}/ack?safety=operator_stop",
                               {"epoch": 7, "result": result}, f"command:{command_id}"), self.client.calls)

    def test_stop_fences_admitted_offer_before_dispatch(self):
        offer = self.offer()
        command = {"id": "stop-pending", "session_id": offer["session_id"], "epoch": offer["epoch"], "kind": "stop"}

        def stop_during_claim(session, epoch):
            result = self.bridge.command(command)
            self.assertEqual(result, {"stopped": True, "evidence": "dispatch_fenced"})

        self.assertIsNone(self.bridge.offer(offer, stop_during_claim))
        row = self.journal.db.execute("SELECT state,native_id FROM launches WHERE session_id=?", (offer["session_id"],)).fetchone()
        self.assertEqual(tuple(row), ("stopped_before_dispatch", None))
        self.assertIsNone(self.bridge.offer(offer))
        self.assertFalse(any(args[1] in ("start", "kill") for args, _ in self.native.calls))
        self.journal.flush(self.client)
        result = self.bridge.command(command)
        self.assertEqual(result, {"stopped": True, "evidence": "dispatch_fenced"})
        self.journal.flush(self.client)
        receipt = ("POST", f"/api/sessions/{offer['session_id']}/commands/stop-pending/ack?safety=operator_stop",
                   {"epoch": offer["epoch"], "result": result}, "command:stop-pending")
        self.assertEqual(self.client.calls.count(receipt), 2)

    def test_stop_can_fence_while_native_launcher_is_preparing(self):
        offer = self.offer()
        command = {"id": "stop-during-preparation", "session_id": offer["session_id"],
                   "epoch": offer["epoch"], "kind": "stop"}
        launch = self.bridge.launcher.launch

        def stop_then_launch(task_id, specification):
            result = self.bridge.command(command)
            self.assertEqual(result, {"stopped": True, "evidence": "dispatch_fenced"})
            return launch(task_id, specification)

        with patch.object(self.bridge.launcher, "launch", side_effect=stop_then_launch):
            self.assertIsNone(self.bridge.offer(offer))
        state = self.journal.db.execute("SELECT state FROM launches").fetchone()[0]
        self.assertEqual(state, "stopped_before_dispatch")
        self.assertFalse(any(args[1] in {"start", "kill"} for args, _ in self.native.calls))

    def test_stop_without_local_launch_fences_replayed_offer_and_leaves_tagged_process_alone(self):
        offer = self.offer()
        session, epoch = offer["session_id"], offer["epoch"]
        tag = "task-hub2-" + session
        self.native.process = {"id": "1b2f9c3e-4d5a-46b7-8c9d-0e1f2a3b4c5d", "tag": tag,
                               "workspace": str(self.root), "phase": "running", "containment_empty": False}
        command = {"id": "stop-untracked", "session_id": session, "epoch": epoch,
                   "kind": "stop", "pre_native": True, "tag": tag}
        result = self.bridge.command(command)
        self.assertFalse(result["stopped"])
        self.assertEqual(result["error"], "stop_unconfirmed")
        self.assertEqual(self.native.process["phase"], "running")
        self.assertIsNone(self.bridge.offer(offer))
        self.assertIsNone(self.bridge.offer({**offer, "claimed": True}))
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.journal.db.execute("SELECT epoch FROM stop_fences WHERE session_id=?", (session,)).fetchone()[0], epoch)
        self.journal.flush(self.client)
        self.assertIn(("POST", f"/api/sessions/{session}/commands/stop-untracked/ack?safety=operator_stop",
                       {"epoch": epoch, "result": result}, "command:stop-untracked"), self.client.calls)

    def test_stale_pre_native_stop_cannot_kill_a_newer_epoch_launch(self):
        session = "session-epoch-fence"
        self.insert_orphan_launch(session, "op-epoch-2", epoch=2, state="launching")
        self.native.process = {"id": "1b2f9c3e-4d5a-46b7-8c9d-0e1f2a3b4c5d",
                               "tag": "task-hub2-" + session, "workspace": str(self.root),
                               "phase": "running", "containment_empty": False}
        with self.assertRaisesRegex(ValueError, "command_fence_conflict"):
            self.bridge.command({"id": "old-stop-epoch-1", "session_id": session,
                                 "epoch": 1, "kind": "stop", "pre_native": True,
                                 "workspace": str(self.root), "tag": "task-hub2-" + session})
        self.assertEqual(self.native.process["phase"], "running")
        self.assertEqual(self.native.calls, [])

    def test_legacy_unbound_launch_does_not_claim_or_stop_process_by_tag(self):
        self.insert_orphan_launch()
        self.native.process = {"id": "1b2f9c3e-4d5a-46b7-8c9d-0e1f2a3b4c5d",
                               "tag": "task-hub2-session-orphan", "workspace": str(self.root),
                               "phase": "running", "containment_empty": False}
        self.assertIsNone(self.bridge.live_sessions()[0]["native_id"])
        result = self.bridge.command({"id": "stop-orphan-live", "session_id": "session-orphan",
                                      "epoch": 7, "kind": "stop"})
        self.assertEqual(result["error"], "stop_unconfirmed")
        self.reconcile_with_census()
        row = self.journal.db.execute("SELECT state,native_id FROM launches WHERE session_id='session-orphan'").fetchone()
        self.assertEqual(tuple(row), ("aborting", None))
        self.assertEqual(self.native.process["phase"], "running")
        self.assertEqual([args[1:] for args, _ in self.native.calls], [['list', '--all', '--json']])

    def reconcile_with_census(self):
        """Census runs off the control loop; wait for its single worker, never in production."""
        from agent_hub_host.launch_reaper import observation_thread
        self.bridge.reconcile()
        thread = observation_thread(self.bridge)
        if thread is not None:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.bridge.reconcile()

    def test_reconcile_closes_legacy_launch_with_unconfirmed_failure(self):
        self.insert_orphan_launch()
        self.reconcile_with_census()
        state = self.journal.db.execute(
            "SELECT state FROM launches WHERE session_id='session-orphan'").fetchone()[0]
        self.assertEqual(state, "launch_failed_unconfirmed")
        self.bridge.reconcile()
        row = self.journal.db.execute('SELECT * FROM launches').fetchone()
        payload = json.loads(row['legacy_failure_json'])
        self.assertEqual(payload['native_outcome'], 'unconfirmed')
        self.assertEqual(payload['failure_kind'], 'legacy_census_absent')
        self.assertEqual(payload['native_id'], None)
        self.assertNotIn('native_exit_confirmed', payload)
        self.assertNotIn('no_dispatch', payload)
        self.assertNotIn('exit_code', payload)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 1)
        self.client.fail = True
        with self.assertRaises(ApiError):
            self.journal.flush(self.client)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 1)
        self.client.fail = False
        self.journal.flush(self.client)
        self.assertEqual(self.client.calls[-1][2], payload)
        reopened = Journal(self.journal.path)
        try:
            saved = reopened.db.execute('SELECT state,legacy_failure_json FROM launches').fetchone()
            self.assertEqual(saved['state'], 'launch_failed_unconfirmed')
            self.assertEqual(json.loads(saved['legacy_failure_json']), payload)
        finally:
            reopened.close_thread()

    def test_legacy_no_match_closes_even_when_workspace_is_deleted(self):
        self.insert_orphan_launch(state='aborting')
        workspace = self.root / 'deleted'
        workspace.mkdir()
        with self.journal.db:
            self.journal.db.execute('UPDATE launches SET workspace=?', (str(workspace),))
        workspace.rmdir()
        self.reconcile_with_census()
        row = self.journal.db.execute('SELECT state,legacy_failure_json FROM launches').fetchone()
        self.assertEqual(row['state'], 'launch_failed_unconfirmed')
        self.assertEqual(json.loads(row['legacy_failure_json'])['evidence']['workspace'], str(workspace))
        self.assertFalse(any(args[1] in {'status', 'kill'} for args, _ in self.native.calls))

    def test_legacy_census_failure_retains_original_state_and_no_receipt(self):
        self.insert_orphan_launch(state='aborting')
        from agent_hub_host import launch_reaper

        def check_invalid_census(raw):
            # Keep each response installed until the asynchronous reader exits.
            # Disable backoff only here so every malformed case gets a fresh read.
            with patch.object(launch_reaper, 'CENSUS_RETRY_SECONDS', 0), patch.object(
                    self.bridge.launcher, 'runner',
                    return_value=subprocess.CompletedProcess(['a'], 0, raw, '')) as runner:
                self.bridge.reconcile()
                worker = launch_reaper.observation_thread(self.bridge)
                if worker is not None:  # Completed workers clear their own handle.
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
                runner.assert_called_once()
            self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'aborting')
            self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

        for raw in ('null', '{"sessions":[]}', '[{"id":"short"}]'):
            with self.subTest(raw=raw):
                check_invalid_census(raw)
        row = {'id': '11111111-1111-4111-8111-111111111111', 'tag': 'other',
               'workspace': str(self.root), 'schema_version': 1}
        with patch('agent_hub_host.native_inventory.MAX_CENSUS_ROWS', 0):
            check_invalid_census(json.dumps([row]))

    def test_legacy_failure_receipt_and_terminal_journal_commit_together(self):
        self.insert_orphan_launch(state='aborting')
        inventory = self.bridge.launcher.inventory()
        row = self.journal.db.execute('SELECT * FROM launches').fetchone()
        with patch.object(self.journal, 'enqueue', side_effect=sqlite3.OperationalError('failed outbox write')):
            with self.assertRaises(sqlite3.OperationalError):
                self.bridge.settle_legacy_unobserved_launch(row, inventory)
        saved = self.journal.db.execute('SELECT state,legacy_failure_json FROM launches').fetchone()
        self.assertEqual(tuple(saved), ('aborting', None))
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET tag='wrong-tag'")
        self.reconcile_with_census()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'aborting')

    def test_legacy_resolution_cas_preserves_native_binding_and_inflight_attempt(self):
        for mutation in ('native_id', 'epoch', 'native_dispatch_started', 'inflight'):
            with self.subTest(mutation=mutation):
                with self.journal.db:
                    self.journal.db.execute('DELETE FROM launches')
                self.bridge._inflight.clear()
                self.insert_orphan_launch(state='aborting')
                inventory = self.bridge.launcher.inventory()
                original = self.journal.db.execute('SELECT * FROM launches').fetchone()
                if mutation == 'inflight':
                    self.bridge._inflight.add(original['session_id'])
                else:
                    value = {'native_id': '11111111-1111-4111-8111-111111111111',
                             'epoch': 8, 'native_dispatch_started': 1}[mutation]
                    with self.journal.db:
                        self.journal.db.execute('UPDATE launches SET '+mutation+'=?', (value,))
                self.bridge.settle_legacy_unobserved_launch(original, inventory)
                self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'aborting')
                self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

    def test_non_stop_command_still_refused_for_launch_orphan(self):
        self.insert_orphan_launch()
        sent = []
        class Socket:
            def send(self, value):
                sent.append(json.loads(value))
        self.bridge.dispatch({"type": "session.command", "command": {
            "id": "cap-orphan", "session_id": "session-orphan", "epoch": 7, "kind": "capture"}}, Socket(), None)
        self.assertEqual(sent[0]["type"], "host.error")
        self.assertEqual(sent[0]["reason"], "command_fence_conflict")

    def test_capture_reads_bound_headless_stdout_through_existing_command_fence(self):
        from agent_hub_host.task_output import prepare_output
        self.bridge.offer(self.offer())
        row=self.journal.db.execute('SELECT * FROM launches').fetchone()
        spec={'workspace':row['workspace'],'operation_id':row['operation_id'],'epoch':row['epoch']}
        task='hub2-'+row['session_id']
        binding=prepare_output(task,spec,'synthetic-profile','codex','synthetic prompt')
        directory=Path(row['workspace']).joinpath(*binding['parts'])
        record={'session_id':row['native_id'],'tag':row['tag'],'workspace':row['workspace'],
                'created_at_ms':1,'task_output':binding}
        (Path(row['workspace'])/'.local'/('launch-'+task+'.json')).write_text(json.dumps(record))
        start={'schema_version':1,'parent_session':{'id':row['native_id'],'tag':row['tag'],'workspace':row['workspace']},
               'cwd':row['workspace'],'output_dir':str(directory),'profile':'synthetic-profile','engine':'codex',
               'started_ms':int(time.time()*1000),'prompt_sha256':binding['prompt_sha256']}
        (directory/'START.json').write_text(json.dumps(start))
        (directory/'stdout.log').write_text('real child stdout')
        result=self.bridge.command({'id':'bound-capture','session_id':row['session_id'],'epoch':row['epoch'],'kind':'capture'})
        self.assertEqual(result['output'],'real child stdout')
        screen=self.bridge.command({'id':'screen-capture','session_id':row['session_id'],'epoch':row['epoch'],'kind':'capture','mode':'screen'})
        self.assertEqual(screen['output'],'hello')
        with self.assertRaisesRegex(ValueError,'command_fence_conflict'):
            self.bridge.command({'id':'wrong-epoch-capture','session_id':row['session_id'],'epoch':row['epoch']+1,'kind':'capture'})

    def test_capture_on_platform_without_safe_file_reads_uses_native_pane(self):
        self.bridge.offer(self.offer())
        with patch.object(os,'supports_dir_fd',set()):
            captured=self.bridge.command({'id':'fallback-capture','session_id':'session-1','epoch':1,'kind':'capture'})
        self.assertEqual(captured['output'],'hello')

    def test_no_shell_flags_and_fenced_capture_stop(self):
        self.bridge.offer(self.offer())
        capture = self.bridge.command({"id": "capture-1", "session_id": "session-1", "epoch": 1, "kind": "capture"})
        self.assertEqual(capture["output"], "hello")
        result = self.bridge.command({"id": "stop-1", "session_id": "session-1", "epoch": 1, "kind": "stop"})
        self.assertIs(result["stopped"], True)
        self.assertTrue(all(not options.get("shell") for _, options in self.native.calls))

    def test_private_config_and_external_http_refusal(self):
        path = self.root / "config/client.json"
        save_config(path, {"token": "secret"})
        self.assertEqual(json.loads(path.read_text()), {"token": "secret"})
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            Client("http://example.com", "secret")
        with self.assertRaises(ValueError):
            Client("https://user:pass@example.com", "secret")
        with self.assertRaises(ValueError):
            Client("https://example.com").request("GET", "//attacker.invalid/")

    def test_http_requests_identify_the_hub2_host_agent(self):
        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"{}"

        class Opener:
            def open(self, request, timeout):
                captured["request"] = request
                captured["timeout"] = timeout
                return Response()

        with patch("agent_hub_host.client.urllib.request.build_opener", return_value=Opener()):
            result = Client("https://hub.example", "secret-token").request("GET", "/api/health")

        self.assertEqual(result, {})
        self.assertEqual(captured["request"].get_header("User-agent"), "agent-hub2-host/2.0")
        self.assertEqual(captured["request"].get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(captured["timeout"], 30)

    def test_top_level_status_command_uses_the_hub_status_endpoint(self):
        output = io.StringIO()
        config = self.root / "operator.json"
        with patch("agent_hub_host.cli.Client", return_value=self.client), redirect_stdout(output):
            result = cli_main(["--config", str(config), "--server", "https://hub.example", "status"])

        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), "{}\n")
        self.assertEqual(self.client.calls, [("GET", "/api/status", None, None)])

    def test_session_offer_failure_reports_named_cause_and_detail(self):
        sent = []
        class Socket:
            def send(self, value):
                sent.append(json.loads(value))
        missing = self.root / "does-not-exist"
        offer = self.offer(session_id="sess-missing-ws", operation_id="op-missing-ws:0")
        offer["launch"]["workspace"] = str(missing)
        with self.assertLogs("agent_hub_host.agent", level="ERROR"):
            self.bridge.dispatch({"type": "session.offer", "offer": offer}, Socket(), None)
        self.assertEqual(sent[-1]["type"], "host.error")
        self.assertEqual(sent[-1]["stage"], "host_launch")
        self.assertEqual(sent[-1]["reason"], "workspace_unavailable")
        self.assertEqual(sent[-1]["epoch"], offer["epoch"])
        self.assertEqual(sent[-1]["detail"], "path does not exist; Hub will not create it")
        self.assertNotIn(str(missing), json.dumps(sent[-1]))

        with patch("agent_hub_host.agent.prepare_workspace",
                   side_effect=ValueError("implement_worktree_branch_in_use worktree=/wt/stale lock_session=dead-1")):
            offer2 = self.offer(session_id="sess-wt-in-use", operation_id="op-wt-in-use:0")
            with self.assertLogs("agent_hub_host.agent", level="ERROR"):
                self.bridge.dispatch({"type": "session.offer", "offer": offer2}, Socket(), None)
        self.assertEqual(sent[-1]["reason"], "implement_worktree_branch_in_use")
        self.assertEqual(sent[-1]["stage"], "host_launch")
        self.assertEqual(sent[-1]["detail"], "Workspace intake branch is in use by another worktree.")
        self.assertNotIn("/wt/stale", json.dumps(sent[-1]))
        self.assertNotIn("dead-1", json.dumps(sent[-1]))

        # DESKTOP-FP4OP26 (intake 2699b8d7): the real host error must reach the
        # session instead of the generic "Host operation failed.".
        with patch("agent_hub_host.agent.prepare_workspace",
                   side_effect=ValueError("implement_worktree_git_failed operation=rev-parse exit_code=128")):
            offer3 = self.offer(session_id="sess-git-failed", operation_id="op-git-failed:0")
            with self.assertLogs("agent_hub_host.agent", level="ERROR"):
                self.bridge.dispatch({"type": "session.offer", "offer": offer3}, Socket(), None)
        self.assertEqual(sent[-1]["reason"], "implement_worktree_git_failed")
        self.assertEqual(sent[-1]["stage"], "host_launch")
        self.assertEqual(sent[-1]["detail"], "Workspace git operation failed. (operation=rev-parse exit_code=128)")

    def test_validate_launch_unwraps_missing_implement_worktree_to_parent_checkout(self):
        from agent_hub_host.implement_workspace import _identity_and_ref
        checkout = self.root / "checkout"
        checkout.mkdir()
        _, digest, _ = _identity_and_ref("intake-1", "org/repo")
        worktree = checkout / ".local" / "hub-worktrees" / digest
        offer = self.offer(session_id="sess-unwrap", operation_id="op-unwrap:0")
        offer["intake_id"] = "intake-1"
        offer["project_id"] = "org/repo"
        offer["launch"]["purpose"] = "implement"
        offer["launch"]["workspace"] = str(worktree)
        self.assertEqual(self.bridge.validate_launch(offer)["workspace"], str(checkout.resolve()))

        offer["launch"]["purpose"] = "review"
        with self.assertRaisesRegex(ValueError, "workspace_unavailable"):
            self.bridge.validate_launch(offer)

        offer["launch"]["purpose"] = "implement"
        offer["launch"]["workspace"] = str(checkout / ".local" / "hub-worktrees" / ("0" * 64))
        with self.assertRaisesRegex(ValueError, "workspace_unavailable"):
            self.bridge.validate_launch(offer)

        # Missing detached worktree and legacy nested worktree unwrap to the parent checkout.
        detached = checkout / ".local" / "hub-worktrees" / ("detached-" + "a" * 24)
        offer["launch"]["workspace"] = str(detached)
        self.assertEqual(self.bridge.validate_launch(offer)["workspace"], str(checkout.resolve()))

        nested = detached / ".local" / "hub-worktrees" / digest
        offer["launch"]["workspace"] = str(nested)
        self.assertEqual(self.bridge.validate_launch(offer)["workspace"], str(checkout.resolve()))

    def test_is_session_dead_checks_journal_and_api(self):
        with self.journal.db:
            self.journal.db.execute(
                "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,interactive,state) "
                "VALUES('op-dead','dead-local',1,'d','/w','t',0,'exited')"
            )
            self.journal.db.execute(
                "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,interactive,state) "
                "VALUES('op-live','live-local',1,'d','/w','t',0,'running')"
            )
        self.assertTrue(self.bridge.is_session_dead("dead-local"))
        self.assertFalse(self.bridge.is_session_dead("live-local"))
        with patch.object(self.client, "request", return_value={"session": {"state": "failed"}}):
            self.assertTrue(self.bridge.is_session_dead("remote-failed"))
        with patch.object(self.client, "request", return_value={"session": {"state": "running"}}):
            self.assertFalse(self.bridge.is_session_dead("remote-running"))
        with patch.object(self.client, "request", side_effect=ApiError("not found", status=404)):
            self.assertTrue(self.bridge.is_session_dead("remote-404"))
        with patch.object(self.client, "request", side_effect=ApiError("unavailable", status=503)):
            self.assertFalse(self.bridge.is_session_dead("remote-503"))


    def test_launch_privacy_closed_typed_codes_and_hostile_exception(self):
        from agent_hub_host.agent import closed_host_failure
        class Hostile(RuntimeError):
            def __str__(self):
                raise AssertionError('must never stringify private error')
        for error in [RuntimeError('opaque_secret'), ValueError('opaque_secret path=/PRIVATE/prompt'),
                      TypeError('PRIVATE credential prompt'), Hostile('PRIVATE'),
                      RuntimeError({'private': 'PRIVATE'})]:
            fields = self.bridge._undispatched_failure_fields(error)
            self.assertEqual(fields, {'failure_reason':'native_dispatch_not_started',
                                     'detail':'Native launch did not start.'})
            reason, detail = closed_host_failure(error)
            self.assertEqual(reason, 'host_operation_failed')
            self.assertRegex(detail, r'^Host operation failed\. \(error_class=[a-z_]+\)$')
            self.assertNotIn('PRIVATE', detail)
        self.assertEqual(self.bridge._undispatched_failure_fields(ValueError('workspace_unavailable')),
                         {'failure_reason':'workspace_unavailable','detail':'path does not exist; Hub will not create it'})
        self.assertEqual(closed_host_failure(ApiError('PRIVATE',code='provider_auth_failed')),
                         ('provider_auth_failed','Provider credential preparation was refused.'))
        for code in ['headless_effort_unsupported','implement_worktree_path_untrusted']:
            self.assertEqual(closed_host_failure(ValueError(code)), (code,'Launch preparation was refused.'))
        self.assertEqual(closed_host_failure(ValueError('detached_worktree_requires_git_repository')),
                         ('detached_worktree_requires_git_repository', 'Detached git worktree requires a git repository.'))
        self.assertEqual(closed_host_failure(ValueError('detached_worktree_requires_launch_key')),
                         ('detached_worktree_requires_launch_key', 'Detached git worktree requires a launch key.'))
        self.assertEqual(self.bridge._undispatched_failure_fields(None), {})
        # Typed refusals with parameters keep their code and only closed facts
        # (fail loudly, intake 2699b8d7); paths and free text are dropped.
        self.assertEqual(closed_host_failure(ValueError('workspace_unavailable path=/PRIVATE/prompt')),
                         ('workspace_unavailable','path does not exist; Hub will not create it'))
        self.assertEqual(closed_host_failure(ValueError('implement_worktree_git_failed operation=rev-parse exit_code=128')),
                         ('implement_worktree_git_failed','Workspace git operation failed. (operation=rev-parse exit_code=128)'))
        self.assertEqual(closed_host_failure(ValueError('implement_worktree_git_failed operation=PRIVATE reason=timeout')),
                         ('implement_worktree_git_failed','Workspace git operation failed.'))
        self.assertEqual(closed_host_failure(ValueError('implement_worktree_owner_conflict worktree=C:/PRIVATE')),
                         ('implement_worktree_owner_conflict','Launch preparation was refused.'))
        self.assertEqual(closed_host_failure(ValueError('implement_worktree_locked worktree=/PRIVATE lock=x')),
                         ('implement_worktree_locked','Workspace intake worktree is locked.'))
        # Free text after a path never supplies facts (review of PR 728).
        self.assertEqual(closed_host_failure(ValueError('implement_worktree_locked worktree=C:/Some User/wt lock=x reason=injected status=injected')),
                         ('implement_worktree_locked','Workspace intake worktree is locked.'))
        self.assertEqual(self.bridge._undispatched_failure_fields(ValueError('implement_worktree_git_failed operation=fetch exit_code=1')),
                         {'failure_reason':'implement_worktree_git_failed',
                          'detail':'Workspace git operation failed. (operation=fetch exit_code=1)'})

    def test_launch_privacy_actual_undispatched_receipt_has_no_private_payload(self):
        class Hostile(RuntimeError):
            def __str__(self):raise AssertionError('no coercion')
        for index, error in enumerate([TypeError('PRIVATE /secret/path prompt body'),
                                      RuntimeError('opaque_secret'), Hostile('PRIVATE')]):
            offer=self.offer(session_id='privacy-'+str(index),operation_id='privacy-op-'+str(index))
            with patch.object(self.bridge.launcher, 'launch', side_effect=error), \
                    self.assertLogs("agent_hub_host.agent", level="ERROR") as journal_log:
                self.assertIsNone(self.bridge.offer(offer,None))
            log = '\n'.join(journal_log.output)
            self.assertIn('Traceback (most recent call last):', log)
            self.assertIn(type(error).__name__, log)
            self.assertNotIn('PRIVATE', log)
            row=self.journal.db.execute('SELECT payload FROM outbox WHERE key LIKE ?',
                                       ('no-dispatch:'+offer['operation_id']+':%',)).fetchone()
            payload=json.loads(row[0])
            self.assertEqual(payload['failure_reason'],'native_dispatch_not_started')
            self.assertEqual(payload['detail'],'Native launch did not start.')
            self.assertTrue(payload['no_dispatch']);self.assertIsNone(payload['native_id'])
            self.assertNotIn('PRIVATE',row[0]);self.assertNotIn('opaque_secret',row[0])
        self.assertEqual(self.native.calls,[])

    def test_launch_privacy_dispatch_socket_never_formats_hostile_error(self):
        class Hostile(RuntimeError):
            def __str__(self):raise AssertionError('no coercion')
        sent=[]
        class Socket:
            def send(self,value):sent.append(json.loads(value))
        offer=self.offer()
        with patch.object(self.bridge,'offer',side_effect=Hostile('PRIVATE /secret/path prompt')):
            with self.assertLogs('agent_hub_host.agent',level='ERROR'):
                self.bridge.dispatch({'type':'session.offer','offer':offer},Socket(),None)
        self.assertEqual(sent[-1]['reason'],'host_operation_failed')
        self.assertEqual(sent[-1]['stage'],'host_launch')
        self.assertEqual(sent[-1]['detail'],'Host operation failed. (error_class=runtime_error)')
        self.assertNotIn('PRIVATE',json.dumps(sent))

    # --- Same-journal pre-dispatch physical RAM admission (intake 111b251b). ---

    def reservations(self):
        return [tuple(row) for row in self.journal.db.execute(
            'SELECT operation_id,session_id,epoch,native_id,allowance_bytes FROM resource_reservations')]

    def exact_headroom(self, spare):
        # Physical sample = floor + one new allowance + spare bytes above it.
        self.sample_available[0] = (resource_admission.RESERVED_FLOOR_BYTES
                                    + resource_admission.DEFAULT_ALLOWANCE_BYTES + spare)

    def quiet_census(self):
        # Registry observation stays synthetic-empty so admission mechanics
        # tests make no census-related native calls of their own and every
        # other attempt keeps its full conservative allowance.
        self.bridge.launcher.raw_census_response = lambda: '[]'

    def test_admission_samples_physical_ram_and_binds_reservation_before_dispatch(self):
        self.exact_headroom(4096)  # exactly floor + one allowance + spare passes
        self.bridge.offer(self.offer())
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 1)
        argv = next(args for args, _ in self.native.calls if args[1] == 'start')
        self.assertEqual(argv[argv.index('--memory') + 1], '1500M')
        self.assertEqual(argv[argv.index('--pids') + 1], '256')
        row = self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()
        self.assertEqual(tuple(row), ('running', 1))
        native_id = self.native.process['id']
        self.assertEqual(self.reservations(), [('operation-1', 'session-1', 1, native_id,
                                                resource_admission.DEFAULT_ALLOWANCE_BYTES)])

    def test_admission_wait_past_bound_settles_expired_not_queue_full(self):
        # Intake a7a5b378: scarce headroom never converts into a
        # host_launch_queue_full refusal. When the wait outlives the launch
        # (here the queue horizon is already spent), the attempt settles as
        # expired without starting and without failing the intake on the
        # queue-full code.
        self.exact_headroom(-1)  # one byte below the floor+allowance headroom
        self.quiet_census()
        with patch.object(Bridge, 'admission_queue_horizon_seconds', 0):
            self.assertIsNone(self.bridge.offer(self.offer()))
        self.assertFalse(any(args[1] == 'start' for args, _ in self.native.calls))
        row = self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 0))
        self.assertEqual(self.reservations(), [])
        receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertTrue(receipt['no_dispatch'])
        self.assertEqual(receipt['failure_reason'], 'offer_expired')
        self.assertFalse(any('host_launch_queue_full' in row[0] for row in
                             self.journal.db.execute('SELECT payload FROM outbox').fetchall()))

    def test_ram_headroom_refusal_waits_reports_queued_and_launches_when_headroom_frees(self):
        # t4016u: a burst exhausts RAM headroom; the start waits (reported as
        # queued on the host) and launches once reservations settle, instead of
        # failing the intake as host_launch_queue_full.
        self.exact_headroom(-1)
        self.quiet_census()
        frames, samples = [], []
        self.bridge._managed_socket = SimpleNamespace(send=lambda raw: frames.append(json.loads(raw)))
        def sample(deadline):
            samples.append(1)
            if len(samples) >= 3:
                self.exact_headroom(4096)
            return self.sample_available[0]
        self.bridge.resource_sample = sample
        with patch('agent_hub_host.agent.ADMISSION_RETRY_SECONDS', 0.01):
            native = self.bridge.offer(self.offer())
        self.assertIsNotNone(native)
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 1)
        self.assertEqual(tuple(self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()), ('running', 1))
        queued = [frame for frame in frames if frame['type'] == 'offer_queued']
        self.assertEqual(queued[0]['session_id'], 'session-1')
        self.assertEqual(queued[0]['cause'], 'ram_headroom')
        self.assertEqual(queued[0]['admission'], {'available_mb': 3547, 'floor_mb': 2048,
                                                 'charged_mb': 0, 'allowance_mb': 1500,
                                                 'remaining_mb': 2047, 'total_mb': 0,
                                                 'shortfall_mb': 1})
        self.assertFalse(any('host_launch_queue_full' in row[0] for row in
                             self.journal.db.execute('SELECT payload FROM outbox').fetchall()))

    def test_ram_headroom_waits_past_the_old_600s_refusal_without_failing(self):
        # Intake a7a5b378: the old 600 s backpressure bound failed the
        # session and intake as host_launch_queue_full / launch_failed. The
        # wait now outlives it: headroom stays scarce for more retries than
        # the old bound allowed (150 x 5 s), then frees, and the launch
        # dispatches with no refusal recorded.
        self.exact_headroom(-1)
        self.quiet_census()
        frames, samples = [], []
        self.bridge._managed_socket = SimpleNamespace(send=lambda raw: frames.append(json.loads(raw)))
        def sample(deadline):
            samples.append(1)
            if len(samples) >= 150:  # past the old 600 s / 5 s give-up
                self.exact_headroom(4096)
            return self.sample_available[0]
        self.bridge.resource_sample = sample
        with patch('agent_hub_host.agent.ADMISSION_RETRY_SECONDS', 0.001):
            native = self.bridge.offer(self.offer())
        self.assertIsNotNone(native)
        self.assertGreaterEqual(len(samples), 150)
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 1)
        self.assertEqual(tuple(self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()), ('running', 1))
        queued = [frame for frame in frames if frame['type'] == 'offer_queued']
        self.assertGreaterEqual(len(queued), 1)
        for frame in queued:
            self.assertEqual(frame['cause'], 'ram_headroom')
            self.assertEqual(frame['admission']['shortfall_mb'], 1)
        self.assertFalse(any('host_launch_queue_full' in row[0] for row in
                             self.journal.db.execute('SELECT payload FROM outbox').fetchall()))

    def test_admission_wait_bound_reads_session_expiry(self):
        # The RAM wait ends at the launch's own runtime deadline (or the
        # queue horizon), read fresh from the journal row each iteration.
        with self.journal.db as db:
            db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,state,interactive,"
                       "runtime_deadline,native_dispatch_started) VALUES(?,?,?,?,?,?,'launching',0,?,0)",
                       ('op-wait', 'session-wait', 1, 'digest', '/owned', 'task-hub2-session-wait',
                        int(time.time() * 1000) - 1000))
        start = time.monotonic()
        self.assertTrue(self.bridge._admission_wait_expired('op-wait', start))
        with self.journal.db as db:
            db.execute("UPDATE launches SET runtime_deadline=? WHERE operation_id='op-wait'",
                       (int(time.time() * 1000) + 60000,))
        self.assertFalse(self.bridge._admission_wait_expired('op-wait', start))

    def test_malformed_worker_caps_refuse_launch_without_clamping(self):
        for memory_mb, pids in ((1501, 256), (1500, 257), (True, 256), ('1500', 256), (0, 256)):
            with self.subTest(memory_mb=memory_mb, pids=pids):
                self.bridge.launcher.config['memory_mb'] = memory_mb
                self.bridge.launcher.config['pids'] = pids
                self.assertIsNone(self.bridge.offer(self.offer()))
                self.assertEqual(self.native.calls, [])
                row = self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()
                self.assertEqual(tuple(row), ('stopped_before_dispatch', 0))
                receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
                self.assertEqual(receipt['failure_reason'], 'launcher_capability_unavailable')
                self.assertEqual(self.reservations(), [])
                with self.journal.db:
                    self.journal.db.execute('DELETE FROM launches')
                    self.journal.db.execute('DELETE FROM outbox')

    def test_sampler_failure_refuses_truthfully_without_marker_or_reservation(self):
        self.quiet_census()
        def broken(deadline):
            raise RuntimeError('host_operation_failed')
        self.bridge.resource_sample = broken
        self.assertIsNone(self.bridge.offer(self.offer()))
        self.assertEqual(self.native.calls, [])
        row = self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 0))
        receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertEqual(receipt['failure_reason'], 'host_operation_failed')
        self.assertEqual(self.reservations(), [])

    def test_expired_dispatch_permit_refuses_spawn_and_releases_proven_no_dispatch(self):
        self.exact_headroom(4096)
        # The committed permit's original deadline is already past when the
        # launcher re-checks it: no fresh window starts after the census or
        # the sample. The launcher reports its positively bounded pre-run refusal.
        import time as _time
        real_permit = resource_admission.DispatchPermit

        def expired_permit(operation_id, session_id, epoch, permit_deadline):
            return real_permit(operation_id, session_id, epoch,
                               permit_deadline=_time.monotonic() - 1)

        with patch.object(resource_admission, 'DispatchPermit', expired_permit):
            self.assertIsNone(self.bridge.offer(self.offer()))
        self.assertFalse(any(args[1] == 'start' for args, _ in self.native.calls))
        row = self.journal.db.execute('SELECT state,native_dispatch_started,native_id FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 1, None))
        self.assertEqual(self.reservations(), [])
        receipt = json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertTrue(receipt['no_dispatch'])

    def permit_expiry_crossing_control(self, fire_sql):
        # Actual NativeLauncher path under a synthetic resource_admission
        # clock: admission commits with the original 100+30 deadline, the
        # entry expiry check passes, and the armed journal proxy consumes the
        # remaining budget during verify_permit's final state/STOP SQL reads
        # (never during the in-transaction admission reads). The runner must
        # not be called. The committed marker remains in the journal and the
        # proven pre-run refusal releases RAM without allowing replay to spawn.
        clock = {'value': 100.0}
        fake_time = SimpleNamespace(monotonic=lambda: clock['value'], time=time.time, sleep=time.sleep)
        real_journal = self.bridge.launcher.journal
        armed = {'on': False}
        verify_sql = ('SELECT state FROM launches WHERE operation_id=?'
                      if 'state' in fire_sql else
                      'SELECT 1 FROM stop_fences WHERE session_id=? AND epoch>=?')

        class CrossingJournal:
            @property
            def db(self):
                return self

            def execute(self, sql, *args, **kwargs):
                if armed['on'] and not real_journal.db.in_transaction and sql.startswith(verify_sql):
                    clock['value'] = 131.0
                return real_journal.db.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(real_journal, name)

        self.bridge.launcher.journal = CrossingJournal()
        self.addCleanup(setattr, self.bridge.launcher, 'journal', real_journal)
        real_launch = self.bridge.launcher.launch

        def armed_launch(task_id, specification):
            armed['on'] = True
            return real_launch(task_id, specification)

        self.exact_headroom(4096)
        self.quiet_census()
        offer = self.offer()
        with patch.object(resource_admission, 'time', fake_time), \
                patch.object(self.bridge.launcher, 'launch', side_effect=armed_launch):
            self.assertIsNone(self.bridge.offer(offer))
        self.assertFalse(any(args[1] == 'start' for args, _ in self.native.calls))  # runner never called
        row = self.journal.db.execute('SELECT state,native_dispatch_started,native_id FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 1, None))
        self.assertEqual(self.reservations(), [])
        # The same offer cannot re-execute even after RAM was returned.
        with patch.object(resource_admission, 'time', fake_time):
            self.assertIsNone(self.bridge.offer(offer))
        self.assertFalse(any(args[1] == 'start' for args, _ in self.native.calls))
        self.assertEqual(self.reservations(), [])
        self.assertTrue(json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])['no_dispatch'])

    def test_permit_expiring_after_state_sql_read_refuses_runner(self):
        self.permit_expiry_crossing_control('SELECT state FROM launches')

    def test_permit_expiring_after_stop_fence_sql_read_refuses_runner(self):
        self.permit_expiry_crossing_control('SELECT 1 FROM stop_fences')

    def test_native_runner_timeout_holds_unbound_custody_after_expiry(self):
        self.exact_headroom(4096)
        self.quiet_census()
        runner = self.bridge.launcher.runner

        def timeout_start(argv, **kwargs):
            if argv[1] == 'start':
                raise subprocess.TimeoutExpired(argv[:2], kwargs['timeout'])
            return runner(argv, **kwargs)

        with patch.object(self.bridge.launcher, 'runner', side_effect=timeout_start):
            with self.assertRaisesRegex(RuntimeError, 'native_start_uncertain'):
                self.bridge.offer(self.offer())
        with self.journal.db as db:
            db.execute('UPDATE launches SET runtime_deadline=?', (int(time.time()*1000)-1000,))
        self.reconcile_with_census()
        self.assertEqual(tuple(self.journal.db.execute('SELECT state,native_dispatch_started,native_id FROM launches').fetchone()),
                         ('expired_unconfirmed', 1, None))
        self.assertEqual(len(self.reservations()), 1)
        self.assertFalse(any(json.loads(item['payload']).get('no_dispatch')
                             for item in self.journal.db.execute('SELECT payload FROM outbox')))

    def test_missing_native_executable_releases_the_committed_reservation(self):
        self.exact_headroom(4096)
        self.quiet_census()
        offer = self.offer()

        def start(argv, **kwargs):
            with patch.object(subprocess, 'Popen', side_effect=FileNotFoundError):
                return native_launch._run_native_start_process(argv, **kwargs)

        with patch.object(self.bridge.launcher, '_invoke_native_start', side_effect=start) as invoke:
            self.assertIsNone(self.bridge.offer(offer))
            self.assertIsNone(self.bridge.offer(offer))
        invoke.assert_called_once()
        row = self.journal.db.execute('SELECT state,native_dispatch_started,native_id FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 1, None))
        self.assertEqual(self.reservations(), [])
        self.assertTrue(json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])['no_dispatch'])

    def host_refusals(self, count):
        """Make aplexer refuse the next `count` starts on its host-wide limits."""
        runner = self.bridge.launcher.runner
        starts = []

        def start(argv, **kwargs):
            if argv[1] != 'start':
                return runner(argv, **kwargs)
            starts.append(kwargs['env'].get('APLEXER_QUEUE_TIMEOUT_MS'))
            if len(starts) <= count:
                return subprocess.CompletedProcess(
                    argv, 1, '', 'a: admission refused: 48 sessions are running, the host cap is 48; nothing was started')
            return runner(argv, **kwargs)

        return starts, patch.object(self.bridge.launcher, 'runner', side_effect=start)

    def test_a_host_at_its_aplexer_limit_queues_the_launch_until_there_is_room(self):
        self.exact_headroom(4096)
        self.quiet_census()
        starts, refusing = self.host_refusals(2)
        with refusing, patch.object(self.bridge, 'report_launch_queued') as queued, \
                patch('agent_hub_host.agent.ADMISSION_RETRY_SECONDS', 0):
            self.assertIsNotNone(self.bridge.offer(self.offer()))
        # aplexer's own queue is off: Hub owns the wait.
        self.assertEqual(starts, ['0', '0', '0'])
        self.assertEqual(queued.call_count, 2)
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'running')

    def test_a_stop_while_the_host_is_full_settles_the_launch_as_never_started(self):
        self.exact_headroom(4096)
        self.quiet_census()
        offer = self.offer()
        starts, refusing = self.host_refusals(99)

        def stop(*args, **kwargs):
            with self.journal.db as db:
                db.execute("UPDATE launches SET state='aborting'")

        with refusing, patch.object(self.bridge, 'report_launch_queued', side_effect=stop), \
                patch('agent_hub_host.agent.ADMISSION_RETRY_SECONDS', 0):
            self.assertIsNone(self.bridge.offer(offer))
        self.assertEqual(len(starts), 2)
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'stopped_before_dispatch')
        self.assertEqual(self.reservations(), [])
        self.assertTrue(json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])['no_dispatch'])

    def test_confirmed_pipe_fork_and_exec_refusals_return_admission_ram(self):
        self.exact_headroom(4096)
        self.quiet_census()
        for error_number in (errno.EMFILE, errno.EAGAIN, errno.ENOMEM, errno.E2BIG):
            with self.subTest(error_number=error_number):
                offer = self.offer()
                offer['session_id'] = 'session-' + str(error_number)
                offer['operation_id'] = 'operation-' + str(error_number)
                failure = OSError(error_number, os.strerror(error_number))

                def start(argv, **kwargs):
                    target, method = (os, 'pipe') if error_number == errno.EMFILE and os.name == 'posix' else (subprocess, 'Popen')
                    with patch.object(target, method, side_effect=failure):
                        return native_launch._run_native_start_process(argv, **kwargs)

                with patch.object(self.bridge.launcher, '_invoke_native_start', side_effect=start):
                    self.assertIsNone(self.bridge.offer(offer))
                row = self.journal.db.execute(
                    'SELECT state,native_dispatch_started,native_id FROM launches WHERE operation_id=?',
                    (offer['operation_id'],)).fetchone()
                self.assertEqual(tuple(row), ('stopped_before_dispatch', 1, None))
                self.assertEqual(self.reservations(), [])
                receipt = self.journal.db.execute('SELECT payload FROM outbox WHERE key=?',
                                                  ('no-dispatch:' + offer['operation_id'] + ':1',)).fetchone()
                self.assertTrue(json.loads(receipt[0])['no_dispatch'])

    def test_os_error_after_child_creation_does_not_prove_no_dispatch(self):
        self.exact_headroom(4096)
        self.quiet_census()
        process = MagicMock()
        process.communicate.side_effect = FileNotFoundError

        def start(argv, **kwargs):
            with patch.object(subprocess, 'Popen', return_value=process):
                return native_launch._run_native_start_process(argv, **kwargs)

        with patch.object(self.bridge.launcher, '_invoke_native_start', side_effect=start):
            with self.assertRaisesRegex(RuntimeError, 'start_command_unavailable'):
                self.bridge.offer(self.offer())
        process.communicate.assert_called_once_with(timeout=35)
        process.kill.assert_called_once()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'aborting')
        self.assertEqual(len(self.reservations()), 1)
        self.assertIsNone(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())

    def test_stop_fenced_midlaunch_admission_refuses_pre_commit(self):
        self.quiet_census()
        offer = self.offer()
        launch = self.bridge.launcher.launch

        def fence_then_launch(task_id, specification):
            with self.journal.db:
                self.journal.db.execute('INSERT INTO stop_fences VALUES(?,?)',
                                        (offer['session_id'], offer['epoch']))
            return launch(task_id, specification)

        with patch.object(self.bridge.launcher, 'launch', side_effect=fence_then_launch):
            self.assertIsNone(self.bridge.offer(offer))
        self.assertEqual(self.native.calls, [])
        row = self.journal.db.execute('SELECT state,native_dispatch_started FROM launches').fetchone()
        self.assertEqual(tuple(row), ('stopped_before_dispatch', 0))
        self.assertEqual(self.reservations(), [])

    def test_qualified_exit_releases_the_exact_reservation(self):
        self.exact_headroom(4096)
        self.bridge.offer(self.offer())
        self.assertEqual(len(self.reservations()), 1)
        self.native.process.update(phase='exited', exit={'code': 0, 'exited_at_ms': int(time.time() * 1000)},
                                   containment_empty=True)
        self.bridge.reconcile()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'exited')
        self.assertEqual(self.reservations(), [])
        self.assertEqual(self.journal.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE path LIKE '%/finish'").fetchone()[0], 1)

    def test_uncertain_aborting_launch_keeps_reservation(self):
        self.exact_headroom(4096)
        self.bridge.offer(self.offer())
        self.native.process = None  # vanished after dispatch: absence is never exit evidence
        with self.journal.db:
            self.journal.db.execute("UPDATE launches SET state='aborting'")
        self.bridge.reconcile()
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0], 'aborting')
        self.assertEqual(len(self.reservations()), 1)

    def test_stop_after_marker_crash_keeps_uncertain_custody_and_reservation(self):
        self.quiet_census()
        self.exact_headroom(4096)
        with self.journal.db as db:
            # A post-marker crash: dispatched, unbound, resident unknown.
            db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,"
                       "state,interactive,runtime_deadline,native_dispatch_started) "
                       "VALUES('operation-1','session-1',1,'digest',?, 'task-hub2-session-1',NULL,"
                       "'launching',0,?,1)", (str(self.root), int(time.time() * 1000) + 60000))
        self.reserve_bytes = resource_admission.DEFAULT_ALLOWANCE_BYTES
        with self.journal.db as db:
            db.execute('INSERT INTO resource_reservations(operation_id,session_id,epoch,digest,attempt,'
                       'native_id,allowance_bytes,updated_at_ms) '
                       "VALUES('operation-1','session-1',1,'digest','attempt',NULL,?,?)",
                       (self.reserve_bytes, int(time.time() * 1000)))
        result = self.bridge.command({'id': 'stop-after-marker', 'session_id': 'session-1',
                                      'epoch': 1, 'kind': 'stop'})
        self.assertEqual(result['error'], 'stop_unconfirmed')
        self.assertFalse(any(args[1] in ('start', 'kill') for args, _ in self.native.calls))
        row = self.journal.db.execute(
            'SELECT state,native_dispatch_started,native_id FROM launches').fetchone()
        self.assertEqual(tuple(row), ('launching', 1, None))
        self.assertEqual(len(self.reservations()), 1)

    def test_admission_is_private_to_this_journal_and_offers_replay_without_readmission(self):
        self.exact_headroom(4096)
        self.bridge.offer(self.offer())
        self.assertEqual(len(self.reservations()), 1)
        self.assertEqual(self.journal.db.execute(
            'SELECT COUNT(*) FROM resource_reservations').fetchone()[0], 1)
        self.bridge.offer(self.offer())  # replayed offer adopts the running native
        self.assertEqual(sum(args[1] == 'start' for args, _ in self.native.calls), 1)
        self.assertEqual(len(self.reservations()), 1)



if __name__ == "__main__":
    unittest.main()



class RetiredLookupRowTest(unittest.TestCase):
    def test_lookup_passes_plain_mapping_to_retired(self):
        import sqlite3
        from types import SimpleNamespace
        from agent_hub_host.agent import Bridge
        conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT 'tag-1' AS tag, '/ws' AS workspace").fetchone()
        seen = []
        bridge = SimpleNamespace(
            native=lambda *a, **k: SimpleNamespace(returncode=1, stdout=''),
            launcher=SimpleNamespace(retired=lambda selector, expected: seen.append(expected.get('tag'))))
        Bridge.lookup(bridge, 'sel', row)
        self.assertEqual(seen, ['tag-1'])


class ResourceHeartbeatLoopTest(unittest.TestCase):
    def test_beats_repeatedly_and_survives_failures(self):
        import threading
        from agent_hub_host.agent import run_heartbeat_loop
        calls, stop = [], threading.Event()
        def beat():
            calls.append(1)
            if len(calls) == 1:
                raise OSError('hub unreachable')
            if len(calls) >= 3:
                stop.set()
        thread = threading.Thread(target=run_heartbeat_loop, args=(beat, stop, 0.01))
        thread.start(); thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(calls), 3)

    def test_interval_is_well_inside_the_hub_staleness_window(self):
        from agent_hub_host.agent import LIVE_SESSION_HEARTBEAT_SECONDS
        self.assertLessEqual(LIVE_SESSION_HEARTBEAT_SECONDS * 4, 300)

class NativeControlTests(unittest.TestCase):
    setUp = HostTests.setUp
    tearDown = HostTests.tearDown

    def command(self, kind='stop', **changes):
        native = '11111111-1111-4111-8111-111111111111'
        self.native.process = {'id': native, 'tag': 'unmanaged', 'workspace': str(self.root),
            'phase': 'running', 'state':'running', 'worker_alive':True, 'created_at_ms':42, 'schema_version': 1}
        command = {'id': '22222222-2222-4222-8222-222222222222', 'target_kind': 'native',
                'protocol': 1, 'machine_id': 'machine-1', 'native_id': native, 'kind': kind,
                'identity': {'id': native, 'tag': 'unmanaged', 'workspace': str(self.root)},
                'deadline_ms': round(time.time()*1000)+60000, **changes}
        if kind == 'send':
            text=changes.get('text','owned synthetic input')
            command.pop('text',None)
            digest=hashlib.sha256(json.dumps([native,command['id'],'unmanaged',str(self.root),42,command['deadline_ms'],text],
                ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            command['submission']={'operation_id':command['id'],'created_at_ms':42,'deadline_ms':command['deadline_ms'],
                'text':text,'request_sha256':digest}
        return command

    def test_stop_positive_exit_replays_after_lost_ack_without_second_kill(self):
        command = self.command()
        result = self.bridge.command(command)
        self.assertTrue(result['stopped'])
        self.assertEqual(result['evidence']['native_id'], command['native_id'])
        self.assertTrue(result['evidence']['containment_empty'])
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM launches').fetchone()[0], 0)
        self.client.fail = True
        with self.assertRaises(ApiError):
            self.journal.flush(self.client)
        self.assertEqual(self.bridge.command(command), result)
        self.assertEqual(sum(args[1] == 'kill' for args, _ in self.native.calls), 1)
        self.client.fail = False
        self.journal.flush(self.client)
        path = self.client.calls[-1][1]
        self.assertEqual(path, f"/api/machines/machine-1/native/{command['native_id']}/commands/{command['id']}/ack")
        self.assertNotIn('/api/sessions/', path)

    def test_unknown_uuid_and_wrong_workspace_never_kill(self):
        for case in ['absent', 'wrong-workspace', 'wrong-tag', 'wrong-uuid']:
            command = self.command(id='33333333-3333-4333-8333-33333333333' + str(len(self.native.calls) % 10))
            if case == 'absent':
                self.native.process = None
            elif case == 'wrong-workspace':
                self.native.process['workspace'] = '/unrelated-workspace'
            elif case == 'wrong-tag':
                self.native.process['tag'] = 'other'
            else:
                self.native.process['id'] = '44444444-4444-4444-8444-444444444444'
            result = self.bridge.command(command)
            self.assertIn('error', result)
        self.assertFalse(any(args[1] == 'kill' for args, _ in self.native.calls))

    def test_no_containment_proof_is_unconfirmed_not_stopped(self):
        command = self.command()
        original = self.native.__call__
        def runner(args, **kw):
            if args[1] == 'kill':
                return subprocess.CompletedProcess(args, 0, '', '')
            return original(args, **kw)
        self.bridge.launcher.runner = runner
        result = self.bridge.command(command)
        self.assertFalse(result['stopped'])
        self.assertEqual(result['error'], 'stop_unconfirmed')

    def test_capture_sanitized_bounded_and_does_not_create_managed_launch(self):
        command = self.command('capture', mode='screen')
        original = self.native.__call__
        def runner(args, **kw):
            if args[1] == 'capture':
                self.native.calls.append((args, kw))
                return subprocess.CompletedProcess(args, 0, '\x1b[31mhello\x00\x07\n' + 'é'*5000, '')
            return original(args, **kw)
        self.bridge.launcher.runner = runner
        result = self.bridge.command(command)
        self.assertLessEqual(len(result['output'].encode()), 4096)
        self.assertTrue(result['output'].startswith('hello\n'))
        self.assertNotIn('\x1b', result['output'])
        self.assertIn('--screen', self.native.calls[-1][0])
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM launches').fetchone()[0], 0)

    def test_send_expiry_and_managed_native_have_no_native_effect(self):
        for kind, extra, reason in [('send', {'deadline_ms': 1}, 'native_command_deadline'),
                                    ('stop', {'deadline_ms': 1}, 'native_command_deadline')]:
            command = self.command(kind, **extra)
            result = self.bridge.command(command)
            self.assertEqual(result['error'], reason)
            self.journal.db.execute('DELETE FROM commands')
        command = self.command()
        self.journal.db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state) VALUES('op','managed',1,'digest',?,?,?,'running')", (str(self.root), 'managed', command['native_id']))
        result = self.bridge.command(command)
        self.assertEqual(result['error'], 'native_target_managed')
        self.assertEqual(self.native.calls, [])

    def test_strict_send_is_journaled_before_effect_and_replay_after_restart_never_sends_twice(self):
        command=self.command('send',text='owned π input\nsecond line')
        original=self.native.__call__
        def checked_runner(args,**kw):
            if args[1]=='send':
                row=self.journal.db.execute('SELECT state FROM commands WHERE id=?',(command['id'],)).fetchone()
                self.assertEqual(row['state'],'executing')
                self.assertNotIn(command['submission']['text'],' '.join(args))
            return original(args,**kw)
        self.bridge.launcher.runner=checked_runner
        result=self.bridge.command(command)
        self.assertEqual(result['submission']['status'],'submitted_verified')
        self.assertIsNone(result['submission']['consumed'])
        self.assertEqual(set(command['identity']),{'id','tag','workspace'})
        self.client.fail=True
        with self.assertRaises(ApiError):self.journal.flush(self.client)
        self.journal.db.close()
        self.journal=Journal(self.root/'private/journal.sqlite');self.bridge.journal=self.journal
        self.bridge.launcher.journal=self.journal
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(sum(args[1]=='send' for args,_ in self.native.calls),1)
        changed=self.command('send',text='changed immutable text')
        with self.assertRaisesRegex(ValueError,'command_id_conflict'):self.bridge.command(changed)
        self.client.fail=False;self.journal.flush(self.client)
        self.assertNotIn(command['submission']['text'],json.dumps(self.client.calls))

    def test_uncertain_strict_send_is_terminal_and_executing_restart_never_dispatches(self):
        command=self.command('send');self.native.fail_send=True
        result=self.bridge.command(command)
        self.assertEqual(result['error'],'native_send_uncertain')
        self.native.fail_send=False
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(sum(args[1]=='send' for args,_ in self.native.calls),1)
        second=self.command('send',id='33333333-3333-4333-8333-333333333333')
        from agent_hub_host.native_launch import canonical
        with self.journal.db:self.bridge.begin_command(second['id'],hashlib.sha256(canonical(second).encode()).hexdigest())
        self.journal.db.close();self.journal=Journal(self.root/'private/journal.sqlite')
        self.bridge.journal=self.journal;self.bridge.launcher.journal=self.journal
        self.assertEqual(self.bridge.command(second)['error'],'native_command_outcome_uncertain')
        self.assertEqual(sum(args[1]=='send' for args,_ in self.native.calls),1)

    def test_strict_send_rechecks_managed_transition_after_census(self):
        command=self.command('send');collect=self.bridge.launcher.inventory
        def raced():
            observed=collect()
            self.journal.db.execute("INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state) VALUES('op','managed',1,'digest',?,?,?,'running')",(str(self.root),'managed',command['native_id']))
            return observed
        self.bridge.launcher.inventory=raced
        self.assertEqual(self.bridge.command(command)['error'],'native_target_managed')
        self.assertFalse(any(args[1]=='send' for args,_ in self.native.calls))

    def test_executing_receipt_after_restart_is_uncertain_without_redispatch(self):
        command = self.command()
        from agent_hub_host.native_launch import canonical
        digest = hashlib.sha256(canonical(command).encode()).hexdigest()
        with self.journal.db:
            self.bridge.begin_command(command['id'], digest)
        self.journal.db.close()
        self.journal = Journal(self.root / 'private/journal.sqlite')
        self.bridge.journal = self.journal
        result = self.bridge.command(command)
        self.assertEqual(result['error'], 'native_command_outcome_uncertain')
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.bridge.command(command), result)

    def test_machine_and_command_digest_identity_fences(self):
        command = self.command(machine_id='other-host')
        with self.assertRaisesRegex(ValueError, 'invalid_native_command'):
            self.bridge.command(command)
        command = self.command('capture')
        self.bridge.command(command)
        with self.assertRaisesRegex(ValueError, 'command_id_conflict'):
            self.bridge.command({**command, 'kind': 'stop'})
        self.assertFalse(any(args[1] == 'kill' for args, _ in self.native.calls))


class RetainedManagedCaptureTests(unittest.TestCase):
    setUp=HostTests.setUp
    tearDown=HostTests.tearDown

    def seed(self,terminal=True):
        from agent_hub_host import task_output
        self.bridge.offer(HostTests.offer(self))
        row=self.journal.db.execute('SELECT * FROM launches').fetchone()
        task='hub2-'+row['session_id'];created=int(time.time()*1000)-1000
        spec={'workspace':str(self.root),'operation_id':row['operation_id'],'epoch':row['epoch']}
        binding=task_output.prepare_output(task,spec,'local-codex','codex','synthetic prompt')
        directory=self.root.joinpath(*binding['parts'])
        record={'session_id':row['native_id'],'workspace':str(self.root),'tag':row['tag'],'created_at_ms':created,'task_output':binding}
        start={'schema_version':1,'parent_session':{'id':row['native_id'],'workspace':str(self.root),'tag':row['tag']},
            'cwd':str(self.root),'output_dir':str(directory),'started_ms':created+1,'profile':'local-codex','engine':'codex','prompt_sha256':binding['prompt_sha256']}
        self.manifest=self.root/'.local'/('launch-'+task+'.json');self.manifest.write_text(json.dumps(record));self.manifest.chmod(0o600)
        (directory/'START.json').write_text(json.dumps(start));(directory/'START.json').chmod(0o600)
        self.stdout=directory/'stdout.log';self.stdout.write_text('retained actual synthetic output\n');self.stdout.chmod(0o664)
        if terminal:self.journal.db.execute("UPDATE launches SET state='exited'")
        request_digest=hashlib.sha256(json.dumps({'kind':'capture','text':None,'epoch':row['epoch']},separators=(',',':')).encode()).hexdigest()
        command={'id':'33333333-3333-4333-8333-333333333333','session_id':row['session_id'],'kind':'capture','epoch':row['epoch'],
            'capture_binding':{'native_id':row['native_id'],'operation_id':row['operation_id'],'request_digest':request_digest}}
        self.native.calls=[]
        return command

    def test_positive_finished_attempt_reads_retained_output_with_no_native_call_and_replays(self):
        command=self.seed();result=self.bridge.command(command)
        self.assertEqual(result['output'],'retained actual synthetic output\n')
        self.assertEqual(result['capture_binding'],command['capture_binding'])
        self.assertEqual(result['capture_source'],'retained_task_output')
        self.assertEqual(self.native.calls,[])
        self.stdout.write_text('changed after receipt')
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(self.native.calls,[])
        self.assertEqual(self.journal.db.execute('SELECT state FROM launches').fetchone()[0],'exited')

    def test_missing_terminal_output_is_typed_and_never_falls_back_to_old_native_pane(self):
        command=self.seed();self.stdout.unlink()
        result=self.bridge.command(command)
        self.assertEqual(result['error'],'task_output_unavailable')
        self.assertNotIn('output',result);self.assertEqual(self.native.calls,[])
        self.assertEqual(self.bridge.command(command),result)

    def test_foreign_binding_epoch_and_screen_fail_before_any_native_or_output_read(self):
        command=self.seed()
        for key,value in [('native_id','foreign'),('operation_id','foreign'),('request_digest','0'*64)]:
            wrong={**command,'id':'44444444-4444-4444-8444-'+str(len(self.native.calls)).zfill(12),'capture_binding':{**command['capture_binding'],key:value}}
            self.journal.db.execute('DELETE FROM commands')
            self.assertEqual(self.bridge.command(wrong)['error'],'capture_failed')
        self.journal.db.execute('DELETE FROM commands')
        with self.assertRaisesRegex(ValueError,'command_fence_conflict'):self.bridge.command({**command,'epoch':command['epoch']+1})
        self.assertEqual(self.bridge.command({**command,'mode':'screen'})['error'],'capture_failed')
        self.assertEqual(self.native.calls,[])

    def test_interrupted_screen_capture_fails_once_without_native_retry_or_input_relaxation(self):
        from agent_hub_host.native_launch import canonical
        command=self.seed(terminal=False);command.pop('capture_binding');command['mode']='screen'
        digest=hashlib.sha256(canonical(command).encode()).hexdigest()
        with self.journal.db:self.bridge.begin_command(command['id'],digest)
        result=self.bridge.command(command)
        self.assertEqual(result,{'error':'capture_outcome_uncertain','reason':'capture_outcome_uncertain'})
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(self.native.calls,[])
        self.assertEqual(self.journal.db.execute('SELECT state FROM commands').fetchone()[0],'done')
        self.assertEqual(json.loads(self.journal.db.execute('SELECT payload FROM outbox WHERE key=?',('command:'+command['id'],)).fetchone()[0])['result'],result)
        with self.assertRaisesRegex(ValueError,'command_id_conflict'):
            self.bridge.command({**command,'mode':None})
        for kind in ['stop']:
            other={**command,'id':'uncertain-'+kind,'kind':kind}
            with self.journal.db:self.bridge.begin_command(other['id'],hashlib.sha256(canonical(other).encode()).hexdigest())
            with self.assertRaisesRegex(RuntimeError,'command_outcome_uncertain'):self.bridge.command(other)
        self.assertEqual(self.native.calls,[])
        send={**command,'id':'uncertain-send','kind':'send'}
        with self.journal.db:self.bridge.begin_command(send['id'],hashlib.sha256(canonical(send).encode()).hexdigest())
        self.assertEqual(self.bridge.command(send),{'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'})
        self.assertEqual(self.native.calls,[])

    def test_initial_screen_capture_exception_is_durable_failure_and_replay_never_calls_native(self):
        command=self.seed(terminal=False);command.pop('capture_binding');command['mode']='screen'
        original=self.bridge.native;captures=[]
        def failing_capture(*args,**kwargs):
            if args[0]=='capture':
                captures.append(args);raise RuntimeError('private native error must not leak')
            return original(*args,**kwargs)
        self.bridge.native=failing_capture
        result=self.bridge.command(command)
        self.assertEqual(result,{'error':'capture_failed','reason':'capture_failed',
            'native_control_stage':'capture_rpc','native_control_error':'unknown'})
        calls=list(self.native.calls)
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(self.native.calls,calls);self.assertEqual(len(captures),1)

    def test_capture_lookup_failure_is_durable_and_never_retried(self):
        command=self.seed(terminal=False);command.pop('capture_binding');command['mode']='screen'
        with patch.object(self.bridge,'resolve_launch_native',side_effect=RuntimeError('private lookup error')) as lookup:
            self.assertEqual(self.bridge.command(command)['error'],'capture_failed')
            self.assertEqual(self.bridge.command(command)['error'],'capture_failed')
            self.assertEqual(lookup.call_count,1)
        self.assertEqual(self.native.calls,[])

    def test_interrupted_bound_terminal_capture_has_no_read_and_preserves_exact_binding(self):
        from agent_hub_host.native_launch import canonical
        command=self.seed();self.stdout.unlink()
        with self.journal.db:self.bridge.begin_command(command['id'],hashlib.sha256(canonical(command).encode()).hexdigest())
        with patch('agent_hub_host.task_output.capture_task_output',side_effect=AssertionError('must not reread')):
            result=self.bridge.command(command)
        self.assertEqual(result['error'],'capture_outcome_uncertain')
        self.assertEqual(result['capture_binding'],command['capture_binding'])
        self.assertEqual(result['capture_source'],'unavailable');self.assertNotIn('output',result)
        self.assertEqual(self.native.calls,[])

    def test_running_legacy_output_keeps_qualified_pane_capture_without_reexecution(self):
        command=self.seed(terminal=False);self.manifest.unlink()
        result=self.bridge.command(command)
        self.assertEqual(result['capture_source'],'native_pane')
        self.assertEqual([args[1] for args,_ in self.native.calls],['status','capture'])

    def test_completion_racing_running_snapshot_never_falls_back_to_retired_pane(self):
        command=self.seed(terminal=False);self.manifest.unlink()
        self.native.process['phase']='exited'
        result=self.bridge.command(command)
        self.assertEqual(result['error'],'task_output_unavailable')
        self.assertEqual([args[1] for args,_ in self.native.calls],['status'])

    def test_private_attempt_failure_never_uses_native_fallback_even_while_running(self):
        command=self.seed(terminal=False);self.stdout.parent.chmod(0o755)
        result=self.bridge.command(command)
        self.assertEqual(result['error'],'task_output_private_path_required')
        self.assertEqual(self.native.calls,[])

    def group_writable_parent_capture(self,terminal):
        command=self.seed(terminal=terminal)
        (self.root/'.local').chmod(0o775)
        (self.root/'.local/hub2-output').chmod(0o775)
        self.assertEqual(self.stdout.parent.stat().st_mode & 0o777,0o700)
        result=self.bridge.command(command)
        self.assertEqual(result.get('output'),'retained actual synthetic output\n')
        self.assertEqual(result['capture_source'],'retained_task_output')
        self.assertEqual(self.native.calls,[])

    def test_running_capture_allows_owned_group_writable_parents_and_private_attempt(self):
        self.group_writable_parent_capture(terminal=False)

    def test_terminal_capture_allows_owned_group_writable_parents_and_private_attempt(self):
        self.group_writable_parent_capture(terminal=True)


    def test_terminal_64k_control_capture_replays_frozen_http_outbox_after_restart(self):
        command=self.seed()
        self.stdout.write_text('evicted-prefix'+'\x00'*65530+'MARKER')
        result=self.bridge.command(command)
        self.assertEqual(len(result['output'].encode()),65536)
        self.assertTrue(result['output'].endswith('MARKER'))
        key='command:'+command['id']
        frozen=self.journal.db.execute('SELECT payload FROM outbox WHERE key=?',(key,)).fetchone()[0]
        self.assertGreater(len(frozen.encode()),65536)
        self.stdout.write_text('different later output')
        self.assertEqual(self.bridge.command(command),result)
        reopened=Journal(self.journal.path)
        try:
            sent=[]
            response=__import__('unittest.mock',fromlist=['MagicMock']).MagicMock()
            response.__enter__.return_value.read.return_value=b'{}'
            opener=__import__('unittest.mock',fromlist=['MagicMock']).MagicMock()
            def post(request,timeout):
                sent.append(json.loads(request.data));return response
            opener.open.side_effect=post
            with patch('agent_hub_host.client.urllib.request.build_opener',return_value=opener):
                reopened.flush(Client('https://hub.test'))
            self.assertIn(json.loads(frozen),sent)
            self.assertEqual(reopened.db.execute('SELECT COUNT(*) FROM outbox WHERE key=?',(key,)).fetchone()[0],0)
        finally:reopened.close_thread()
        self.assertEqual(self.native.calls,[])

    def test_running_legacy_pane_capture_takes_byte_tail_not_character_prefix(self):
        command=self.seed(terminal=False);command.pop('capture_binding');command['mode']='screen'
        native_id=self.journal.db.execute('SELECT native_id FROM launches').fetchone()[0]
        with patch.object(self.bridge,'resolve_launch_native',return_value=(native_id,{'phase':'running'})), \
                patch.object(self.bridge,'native',return_value=__import__('types').SimpleNamespace(stdout='before'+'😀'*20000+'TAIL')):
            result=self.bridge.command(command)
        self.assertTrue(result['output'].endswith('TAIL'))
        self.assertLessEqual(len(result['output'].encode()),65536)
        self.assertGreater(len(result['output'].encode()),65000)
        self.assertNotIn('\ufffd',result['output'])


class ManagedClaudeHostTests(unittest.TestCase):
    setUp=HostTests.setUp
    tearDown=HostTests.tearDown
    offer=HostTests.offer

    def configure(self):
        from agent_hub_host.native_launch import LOCAL_ROUTES
        self.bridge.engines={'claude'}
        self.bridge.launcher.config={'private_provider_homes':True,'routes':{'claude':dict(LOCAL_ROUTES['claude'])}}
        self.bridge.launcher.capabilities=lambda:{'claude':{'headless','effort'}}
        self.bridge.launcher.managed_claude_readiness=lambda:{'sha256':'a'*64}
        self.client.base_url='https://hub.test'

    def managed_offer(self,**changes):
        result=self.offer(account_id='claude',request_digest='b'*64)
        result['launch'].update(engine='claude',model='opus',effort='medium',managed_credential_label='hub-claude')
        result.update(changes)
        return result

    def test_selector_survives_validation_with_exact_account_and_original_request_digest(self):
        self.configure();offer=self.managed_offer()
        launch=self.bridge.validate_launch(offer)
        self.assertEqual(launch['managed_credential_label'],'hub-claude')
        self.assertEqual(launch['account_id'],'claude')
        self.assertEqual(launch['request_digest'],'b'*64)
        for changed in ({'account_id':'other'},{'request_digest':'not-a-digest'}):
            with self.subTest(changed=changed),self.assertRaises(ValueError):self.bridge.validate_launch(self.managed_offer(**changed))
        self.bridge.launcher.managed_claude_readiness=lambda:None
        with self.assertRaisesRegex(ValueError,'managed_exec_unavailable'):self.bridge.validate_launch(offer)

    def test_normal_heartbeat_rechecks_profile_readiness_without_restart_or_changing_base_caps(self):
        self.configure();captured=[];frames=[]
        self.client.heartbeat=lambda *args,**kw:captured.append(args)
        marker='managed:hub-claude:opus:medium:v1'
        self.bridge.launcher.managed_claude_readiness=lambda:None
        self.bridge.heartbeat([],include_native_sessions=False)
        before=captured[-1][2];self.assertNotIn(marker,before)
        self.bridge.launcher.managed_claude_readiness=lambda:{'sha256':'a'*64}
        self.bridge.heartbeat([],include_native_sessions=False)
        self.assertEqual(frames,[],'preconnect HTTP heartbeat owns no socket to bless')
        from types import SimpleNamespace
        socket=SimpleNamespace(send=lambda raw:frames.append(json.loads(raw)))
        self.bridge._managed_socket=socket
        self.bridge.publish_managed_readiness(socket)
        self.assertEqual(frames[-1],{'type':'managed.claude.ready','protocol':'hub2-managed-claude-exec-v1','ready':True})
        self.assertIn(marker,captured[-1][2]);self.assertEqual(set(captured[-1][2])-{marker},set(before))
        self.bridge.launcher.managed_claude_readiness=lambda:None
        self.bridge.heartbeat([],include_native_sessions=False);self.assertNotIn(marker,captured[-1][2])
        self.assertFalse(frames[-1]['ready'])

    def test_explicit_managed_attempt_uses_fixed_profile_without_global_private_home_or_replay(self):
        self.configure();offer=self.managed_offer()
        with patch('agent_hub_host.providers.provision') as provision:
            self.bridge.offer(offer);self.bridge.offer(offer)
        provision.assert_not_called()
        starts=[args for args,kw in self.native.calls if args[1]=='start']
        self.assertEqual(len(starts),1)
        child=starts[0][starts[0].index('--')+1:]
        self.assertEqual(child[child.index('--profile')+1],'hub-hub-claude')
        context_args=[a for a in child if a.startswith('--engine-arg=--hub-managed-claude-context=')]
        self.assertEqual(len(context_args),1)
        intent=json.loads(Path(context_args[0].split('=',2)[2]).read_text())
        self.assertEqual(intent['machine_id'],'machine-1');self.assertEqual(intent['request_digest'],'b'*64)
        self.assertEqual(intent['session_id'],offer['session_id']);self.assertEqual(intent['epoch'],offer['epoch'])
        self.assertNotIn('worker-token',repr(intent));self.assertNotIn('token',repr(intent))

    def test_capability_budget_preserves_existing_tags_and_does_not_probe_when_full(self):
        # Intake 2a10faf7: the two protocol markers are reserved even past a
        # full accepted budget; only the accepted tail is shed to fit them.
        self.configure();captured=[]
        self.client.heartbeat=lambda *args,**kw:captured.append(args)
        tags=['reserved-'+str(i) for i in range(32)]
        self.bridge.advertisement.tags=lambda:tags
        with patch.object(self.bridge.launcher,'managed_claude_readiness') as ready:
            self.bridge.heartbeat([],include_native_sessions=False)
        self.assertEqual(captured[-1][2],tags[:30]+['repo-identity:v1','workspace-preflight:v1']);ready.assert_not_called()

    def test_linux_local_mode_uses_central_claude_when_managed_ready(self):
        from agent_hub_host.native_launch import LOCAL_ROUTES
        self.configure()
        self.bridge.engines = {'claude'}
        self.bridge.launcher.config = {'private_provider_homes': False, 'routes': {'claude': dict(LOCAL_ROUTES['claude'])}}
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless', 'interactive', 'effort'}}
        self.bridge.launcher.managed_claude_readiness = lambda: {'sha256': 'a' * 64}
        captured = []
        self.client.heartbeat = lambda *args, **kw: captured.append(args)
        with patch('agent_hub_host.agent.probe_local_claude_auth_status', return_value='expired') as probe:
            self.bridge.heartbeat([], include_native_sessions=False)
        probe.assert_not_called()
        flags = captured[-1][2]
        self.assertNotIn('auth:expired:l:claude', flags)
        self.assertIn('managed:hub-claude:opus:medium:v1', flags)

        launched = []
        self.bridge.launcher.launch = lambda task_id, spec: (launched.append(dict(spec)), {'session_id': '33333333-3333-4333-8333-333333333333'})[1]
        self.bridge.lookup = lambda native_id, expected=None: {'id': native_id, 'phase': 'running'}
        for idx, (model, interactive) in enumerate((('sonnet', False), ('opus', True)), start=1):
            result = self.offer(account_id='claude', request_digest='b' * 64)
            result['session_id'] = f'session-{model}-{idx}'
            result['operation_id'] = f'op-{model}-{idx}'
            result['launch'].update(engine='claude', model=model, effort='medium', interactive=interactive)
            with patch('agent_hub_host.providers.provision', return_value='/tmp/synthetic/manifest.json') as prov:
                self.bridge.offer(result, lambda *a, **kw: None)
            prov.assert_called_once()
            self.assertIs(prov.call_args.kwargs.get('smoke'), False)
            self.assertEqual(launched[-1]['provider_home'], '/tmp/synthetic/manifest.json')

    def test_linux_hub_hub_claude_profile_route_uses_central_claude_for_interactive_and_headless(self):
        self.configure()
        self.bridge.engines = {'claude'}
        self.bridge.launcher.config = {
            'private_provider_homes': False,
            'routes': {'claude': {'provider': 'claude', 'profile': 'hub-hub-claude'}},
        }
        self.bridge.launcher.capabilities = lambda: {'claude': {'headless', 'interactive', 'goal', 'effort'}}
        self.bridge.launcher.managed_claude_readiness = lambda: {'sha256': 'a' * 64}
        captured = []
        self.client.heartbeat = lambda *args, **kw: captured.append(args)
        with patch('agent_hub_host.agent.probe_local_claude_auth_status', return_value='expired') as probe:
            self.bridge.heartbeat([], include_native_sessions=False)
        probe.assert_not_called()
        flags = captured[-1][2]
        self.assertNotIn('auth:expired:l:claude', flags)
        self.assertIn('managed:hub-claude:opus:medium:v1', flags)

        launched = []
        self.bridge.launcher.launch = lambda task_id, spec: (launched.append(dict(spec)), {'session_id': '33333333-3333-4333-8333-333333333333'})[1]
        self.bridge.lookup = lambda native_id, expected=None: {'id': native_id, 'phase': 'running'}
        for idx, (model, interactive, with_goal) in enumerate((('opus', False, False), ('sonnet', True, False), ('sonnet', True, True)), start=1):
            result = self.offer(account_id='claude', request_digest='b' * 64)
            result['session_id'] = f'session-profile-{model}-{idx}'
            result['operation_id'] = f'op-profile-{model}-{idx}'
            result['launch'].update(engine='claude', model=model, effort='medium', interactive=interactive, with_goal=with_goal)
            with patch('agent_hub_host.providers.provision', return_value='/tmp/synthetic/manifest.json') as prov:
                self.bridge.offer(result, lambda *a, **kw: None)
            prov.assert_called_once()
            self.assertIs(prov.call_args.kwargs.get('smoke'), False)
            self.assertEqual(launched[-1]['provider_home'], '/tmp/synthetic/manifest.json')


class CaptureAckCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'private/journal.sqlite'
        self.journal=Journal(self.path)
        self.addCleanup(self.journal.close_thread)

    @staticmethod
    def payload(output):
        return {'epoch':7,'result':{'output':output,'capture_source':'retained_task_output',
            'capture_binding':{'native_id':'11111111-1111-4111-8111-111111111111',
                               'operation_id':'op-frozen','request_digest':'a'*64}}}

    def test_stage_b_emission_uses_full_64k_with_bounded_json_escaping(self):
        from agent_hub_host.task_output import bounded_capture, CAPTURE_RESULT_JSON_BYTES
        result=bounded_capture('evicted-prefix'+'\0'*65536)
        self.assertEqual(result,'\0'*65536)
        self.assertEqual(len(result.encode()),65536)
        self.assertLessEqual(len(json.dumps({'output':result},ensure_ascii=True).encode()),CAPTURE_RESULT_JSON_BYTES)

    def test_future_large_frozen_receipt_replays_after_unaccepted_or_lost_200(self):
        import urllib.error
        from unittest.mock import MagicMock
        path='/api/sessions/s/commands/c/ack'
        for lost_after_accept in [False,True]:
            with self.subTest(lost_after_accept=lost_after_accept):
                key='command:c'
                payload=self.payload('\0'*65536)
                self.journal.emit(key,path,payload)
                frozen=self.journal.db.execute('SELECT payload FROM outbox WHERE key=?',(key,)).fetchone()[0]
                requests=[];accepted=[]
                response=MagicMock();response.__enter__.return_value.read.return_value=b'{"acknowledged":true}'
                opener=MagicMock()
                def post(request,timeout):
                    requests.append(request.data)
                    self.assertGreater(len(request.data),65536)
                    self.assertLessEqual(len(request.data),401*1024)
                    if len(requests)==1:
                        if lost_after_accept:accepted.append(request.data)
                        raise urllib.error.URLError('synthetic response lost')
                    if not accepted:accepted.append(request.data)
                    self.assertEqual(request.data,accepted[0])
                    return response
                opener.open.side_effect=post
                with patch('agent_hub_host.client.urllib.request.build_opener',return_value=opener):
                    with self.assertRaises(ApiError):self.journal.flush(Client('https://hub.test'))
                    self.assertEqual(self.journal.db.execute('SELECT payload FROM outbox WHERE key=?',(key,)).fetchone()[0],frozen)
                    reopened=Journal(self.path)
                    try:reopened.flush(Client('https://hub.test'))
                    finally:reopened.close_thread()
                self.assertEqual(requests[0],requests[1])
                self.assertEqual(json.loads(requests[1]),json.loads(frozen))
                self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox WHERE key=?',(key,)).fetchone()[0],0)

    def test_capture_only_transport_budget_handles_unicode_and_controls(self):
        from unittest.mock import MagicMock
        for output in ['x'*65536,'\0'*65536,'😀'*16384]:
            response=MagicMock();response.__enter__.return_value.read.return_value=b'{}'
            opener=MagicMock();opener.open.return_value=response
            with patch('agent_hub_host.client.urllib.request.build_opener',return_value=opener):
                Client('https://hub.test').request('POST','/api/sessions/s/commands/c/ack',self.payload(output))
            raw=opener.open.call_args.args[0].data
            self.assertLessEqual(len(raw),401*1024)
            self.assertEqual(json.loads(raw)['result']['output'],output)

    def test_generic_and_non_capture_shapes_keep_existing_transport_limit(self):
        payload=self.payload('\0'*65536)
        for path in ['/api/heartbeat','/api/sessions/s/finish','/api/sessions/s/commands/c/ack?safety=operator_stop',
                     '/api/machines/h/native/n/commands/c/ack']:
            with self.subTest(path=path),self.assertRaisesRegex(ValueError,'request too large'):
                Client('https://hub.test').request('POST',path,payload)
        for result in [{'output':'x'*65537},{'stopped':True,'output':'\0'*65536},
                       {'output':'\0'*65536,'capture_binding':{'unknown':'x'*2000}}]:
            with self.subTest(keys=list(result)),self.assertRaisesRegex(ValueError,'request too large'):
                Client('https://hub.test').request('POST','/api/sessions/s/commands/c/ack',{'epoch':7,'result':result})



class NativeObservationIsolationTests(unittest.TestCase):
    setUp = HostTests.setUp
    tearDown = HostTests.tearDown

    def seed(self, *, healthy_state='running', healthy_phase='running'):
        with self.journal.db:
            self.journal.db.execute('DELETE FROM launches')
            self.journal.db.execute('DELETE FROM outbox')
            for session, native, state in [('a-poison','11111111-1111-4111-8111-111111111111','launching'),
                    ('z-healthy','22222222-2222-4222-8222-222222222222',healthy_state)]:
                self.journal.db.execute('INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,native_dispatch_started) VALUES(?,?,?,?,?,?,?,?,?)',
                    ('op-'+session,session,1,'d'*64,str(self.root),'task-'+session,native,state,1))
        self.rows={row['session_id']:dict(row) for row in self.journal.db.execute('SELECT * FROM launches')}
        self.observations={row['native_id']:{'id':row['native_id'],'tag':row['tag'],'workspace':row['workspace'],
                           'phase':'running','last_activity_ms':123} for row in self.rows.values()}
        self.observations[self.rows['a-poison']['native_id']]['tag']='foreign-private-tag'
        healthy=self.observations[self.rows['z-healthy']['native_id']]
        healthy.update(phase=healthy_phase,containment_empty=True,exit={'code':0,'exited_at_ms':123})
        self.effects=[];self.frames=[];self.help_probes=[]
        def runner(argv,**kwargs):
            if argv[1:] == ['send', '--help']:
                self.assertIsNone(kwargs.get('input'))
                before = json.loads(json.dumps(self.observations))
                result = subprocess.CompletedProcess(argv, 0, STRICT_SEND_HELP, '')
                self.help_probes.append(tuple(argv[1:]))
                self.assertEqual(self.observations, before)
                return result
            self.effects.append(argv[1:])
            if argv[1]=='kill':
                self.assertEqual(argv[2],self.rows['z-healthy']['native_id'])
                healthy.update(phase='exited',containment_empty=True,exit={'code':143,'exited_at_ms':123})
                return subprocess.CompletedProcess(argv,0,'','')
            self.assertEqual(argv[1],'status')
            return subprocess.CompletedProcess(argv,0,json.dumps(self.observations[argv[2]]),'')
        self.bridge.runner=runner
        self.bridge._managed_socket=__import__('types').SimpleNamespace(send=lambda text:self.frames.append(json.loads(text)))
        return self.rows

    def test_bad_first_row_is_omitted_while_healthy_heartbeat_and_finish_progress(self):
        rows=self.seed(healthy_phase='exited')
        captured=[];self.client.heartbeat=lambda *args,**kwargs:captured.append(kwargs['native_sessions'])
        with patch.object(self.bridge.launcher,'finalize',return_value='retired-finished') as finalize, \
                patch.object(self.bridge.launcher,'retired_origin',side_effect=AssertionError('no foreign fallback')):
            self.bridge.heartbeat([])
            self.bridge.reconcile()
        self.assertEqual([row['session_id'] for row in captured[0]],['z-healthy'])
        self.assertEqual(dict(self.journal.db.execute("SELECT * FROM launches WHERE session_id='a-poison'").fetchone()),rows['a-poison'])
        finalize.assert_called_once_with(rows['z-healthy']['native_id'],{'tag':rows['z-healthy']['tag'],'workspace':str(self.root)})
        pending=self.journal.db.execute('SELECT path,payload FROM outbox').fetchall()
        self.assertEqual(len(pending),1);self.assertIn('/z-healthy/finish',pending[0]['path'])
        self.assertTrue(json.loads(pending[0]['payload'])['native_exit_confirmed'])
        self.journal.flush(self.client)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        errors=[frame for frame in self.frames if frame['type']=='host.error']
        self.assertEqual(len(errors),1)
        self.assertEqual(errors[0]['stage'],'host_observation')
        self.assertEqual(errors[0]['epoch'],1)
        self.assertNotIn('foreign-private-tag',json.dumps(errors))
        self.assertNotIn(str(self.root),json.dumps(errors))
        self.assertFalse(any(args[0]=='kill' for args in self.effects))
        self.assertEqual(self.help_probes, [('send', '--help')] if os.sys.platform == 'linux' else [])

    def test_valid_interrupted_bound_launch_still_stops_only_qualified_native(self):
        rows=self.seed(healthy_state='launching')
        with patch.object(self.bridge.launcher,'finalize',return_value='retired-finished'):
            self.bridge.reconcile()
        self.assertEqual([args[1] for args in self.effects if args[0]=='kill'],[rows['z-healthy']['native_id']])
        self.assertEqual(dict(self.journal.db.execute("SELECT * FROM launches WHERE session_id='a-poison'").fetchone()),rows['a-poison'])
        payload=json.loads(self.journal.db.execute('SELECT payload FROM outbox').fetchone()[0])
        self.assertTrue(payload['launch_failed']);self.assertEqual(payload['native_id'],rows['z-healthy']['native_id'])

    def test_command_guard_still_raises_for_foreign_native(self):
        rows=self.seed()
        with self.assertRaisesRegex(RuntimeError,'native_identity_mismatch'):
            self.bridge.command({'id':'guard-stop','session_id':'a-poison','epoch':1,'kind':'stop'})
        self.assertFalse(any(args[0]=='kill' for args in self.effects))
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual(dict(self.journal.db.execute("SELECT * FROM launches WHERE session_id='a-poison'").fetchone()),rows['a-poison'])

    def test_known_observation_failures_isolate_but_programming_and_sql_errors_propagate(self):
        for error in [RuntimeError('private failure'),ValueError('private JSON'),OSError('private path'),
                      subprocess.TimeoutExpired('private command',1)]:
            with self.subTest(kind=type(error).__name__):
                rows=self.seed();lookup=self.bridge.lookup
                def observe(native,*args,**kwargs):
                    if native==rows['a-poison']['native_id']:raise error
                    return lookup(native,*args,**kwargs)
                with patch.object(self.bridge,'lookup',side_effect=observe):
                    self.assertEqual([r['session_id'] for r in self.bridge.live_sessions()],['z-healthy'])
                    self.bridge.reconcile()
                self.assertEqual(dict(self.journal.db.execute("SELECT * FROM launches WHERE session_id='a-poison'").fetchone()),rows['a-poison'])
                self.assertNotIn('private ',json.dumps(self.frames))
        for error in [KeyError('programming'),sqlite3.OperationalError('database')]:
            with self.subTest(kind=type(error).__name__),patch.object(self.bridge,'lookup',side_effect=error):
                # live_sessions feeds the heartbeat: it must log and continue, never kill the host.
                self.assertNotIn('a-poison',[r['session_id'] for r in self.bridge.live_sessions()])
                with self.assertRaises(type(error)):self.bridge.reconcile()

    def test_reports_are_bounded_deduplicated_safe_and_reconnect_retries_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from agent_hub_host.agent import _NATIVE_OBSERVATION_REPORT_LIMIT
        self.seed();self.bridge._managed_socket=None
        row={'session_id':'safe','operation_id':'op:safe','epoch':1}
        self.bridge._report_native_observation(row)
        attempts=[]
        def failed(text):attempts.append(text);raise RuntimeError('private transport failure')
        self.bridge._managed_socket=SimpleNamespace(send=failed)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _:self.bridge._report_native_observation(row),range(32)))
        self.assertEqual(len(attempts),1)
        frames=[];self.bridge._managed_socket=SimpleNamespace(send=lambda text:frames.append(json.loads(text)))
        self.bridge._report_native_observation(row);self.bridge._report_native_observation(row)
        self.assertEqual(len(frames),1)
        for i in range(200):self.bridge._report_native_observation({**row,'session_id':'safe-'+str(i)})
        self.assertEqual(len(frames),_NATIVE_OBSERVATION_REPORT_LIMIT)
        self.assertEqual(len(self.bridge._native_observation_reports[1]),_NATIVE_OBSERVATION_REPORT_LIMIT)
        self.assertTrue(all(len(json.dumps(frame).encode())<1024 for frame in frames))
        fresh=[];self.bridge._managed_socket=SimpleNamespace(send=lambda text:fresh.append(json.loads(text)))
        for unsafe in [{**row,'session_id':'private/path'}, {**row,'operation_id':'unsafe\ncommand'}, {**row,'epoch':True}]:
            self.bridge._report_native_observation(unsafe)
        self.assertEqual(fresh,[])
        self.bridge._report_native_observation(row)
        self.assertEqual(len(fresh),1)

    def test_failed_diagnostic_transport_preserves_healthy_heartbeat_and_outbox(self):
        from types import SimpleNamespace
        rows=self.seed();attempts=[];beats=[]
        def failed(text):
            frame=json.loads(text)
            if frame['type']=='host.error':
                attempts.append(frame)
                raise OSError('private socket detail')
        self.bridge._managed_socket=SimpleNamespace(send=failed)
        self.client.heartbeat=lambda *args,**kwargs:beats.append(kwargs['native_sessions'])
        self.journal.enqueue('existing','/api/sessions/z-healthy/commands/queued/ack',{'epoch':1,'result':{'error':'synthetic_queued_failure'}})
        self.bridge.heartbeat([]);self.bridge.heartbeat([]);self.journal.flush(self.client)
        self.assertEqual([[r['session_id'] for r in beat] for beat in beats],[['z-healthy'],['z-healthy']])
        self.assertEqual(len(attempts),1)
        self.assertFalse(self.journal.db.execute('SELECT 1 FROM outbox').fetchone())
        self.assertEqual(dict(self.journal.db.execute("SELECT * FROM launches WHERE session_id='a-poison'").fetchone()),rows['a-poison'])
        self.assertEqual(self.help_probes, [('send', '--help')] if os.sys.platform == 'linux' else [])


class NativeControlDiagnosticsTests(unittest.TestCase):
    setUp=HostTests.setUp
    tearDown=HostTests.tearDown

    def command(self,kind='capture'):
        offer=HostTests.offer(self)
        self.bridge.offer(offer)
        return {'id':'diagnostic-'+kind,'session_id':offer['session_id'],'epoch':offer['epoch'],
                'kind':kind, **({'mode':'screen'} if kind=='capture' else {})}

    def test_native_control_diagnostic_capture_rpc_error_is_closed_and_replayed(self):
        command=self.command();original=self.bridge.native;calls=[]
        def native(*args,**kwargs):
            if args[0]=='capture':
                calls.append(args);raise RuntimeError('native_command_failed')
            return original(*args,**kwargs)
        self.bridge.native=native
        result=self.bridge.command(command)
        self.assertEqual(result,{'error':'capture_failed','reason':'capture_failed',
            'native_control_stage':'capture_rpc','native_control_error':'native_nonzero'})
        self.assertEqual(self.bridge.command(command),result)
        self.assertEqual(len(calls),1)

    def test_native_control_diagnostic_capture_status_timeout(self):
        command=self.command()
        with patch.object(self.bridge,'resolve_launch_native',side_effect=subprocess.TimeoutExpired('PRIVATE_ARGV',30)):
            result=self.bridge.command(command)
        self.assertEqual(result['error'],'capture_failed')
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('capture_status','timeout'))
        self.assertNotIn('PRIVATE',json.dumps(result))

    def test_native_control_diagnostic_retained_failure_preserves_binding(self):
        command=RetainedManagedCaptureTests.seed(self)
        self.stdout.unlink()
        result=self.bridge.command(command)
        self.assertEqual(result['reason'],'task_output_unavailable')
        self.assertEqual(result['capture_binding'],command['capture_binding'])
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('capture_retained','unavailable'))
        self.assertEqual(self.native.calls,[])

    def test_native_control_diagnostic_stop_status_timeout_no_kill(self):
        command=self.command('stop');command['deadline_ms']=int(time.time()*1000)+60000
        calls=len(self.native.calls)
        with patch.object(self.bridge,'resolve_launch_native',side_effect=subprocess.TimeoutExpired('PRIVATE',5)):
            result=self.bridge.command(command)
        self.assertIs(result['stopped'],False)
        self.assertEqual(result['reason'],'stop_unconfirmed')
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('stop_status','timeout'))
        self.assertEqual(len(self.native.calls),calls)

    def test_native_control_diagnostic_stop_kill_timeout(self):
        command=self.command('stop');command['deadline_ms']=int(time.time()*1000)+60000
        original=self.bridge.native
        def native(*args,**kwargs):
            if args[0]=='kill':
                self.assertLessEqual(kwargs['timeout'],5)
                raise subprocess.TimeoutExpired('PRIVATE',kwargs['timeout'])
            return original(*args,**kwargs)
        self.bridge.native=native
        result=self.bridge.command(command)
        self.assertIs(result['stopped'],False)
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('stop_kill','timeout'))
        self.assertEqual(self.native.process['phase'],'running')

    def test_native_control_diagnostic_stop_verify_timeout_cannot_infer_exit(self):
        command=self.command('stop');command['deadline_ms']=int(time.time()*1000)+60000
        original=self.bridge.lookup;calls=[]
        def lookup(*args,**kwargs):
            calls.append(args)
            if len(calls)>1:
                raise subprocess.TimeoutExpired('PRIVATE',kwargs['timeout'])
            return original(*args,**kwargs)
        self.bridge.lookup=lookup
        result=self.bridge.command(command)
        self.assertIs(result['stopped'],False)
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('stop_verify','timeout'))
        self.assertEqual(self.native.process['phase'],'exited','fakekill alone must not grant proof')

    def test_native_control_diagnostic_stop_qualification_and_success_unchanged(self):
        command=self.command('stop');original=self.bridge.native
        def native(*args,**kwargs):
            if args[0]=='kill':raise RuntimeError('native_command_failed')
            return original(*args,**kwargs)
        self.bridge.native=native
        result=self.bridge.command(command)
        self.assertIs(result['stopped'],False)
        self.assertEqual((result['native_control_stage'],result['native_control_error']),('stop_qualification','unqualified'))
        # A different original command, same owned binding: successful proof has
        # exactly the old fields, no failure metadata and no inferred exit.
        self.bridge.native=original
        result=self.bridge.command(dict(command,id='diagnostic-qualified-stop'))
        self.assertEqual(result,{'stopped':True,'evidence':'native_exit','native_id':self.native.process['id']})

    def test_native_control_diagnostic_classifier_never_stringifies_unknown_error(self):
        from agent_hub_host.agent import native_control_error
        class PrivateError(Exception):
            def __str__(self):raise AssertionError('secret stringification')
        for error in [PrivateError('SECRET'),RuntimeError('SECRET'),ValueError('SECRET')]:
            self.assertEqual(native_control_error(error),'unknown')
        control=KeyboardInterrupt('ORIGINAL_CONTROL')
        from agent_hub_host.agent import native_control_step
        def cancelled():raise control
        with self.assertRaises(KeyboardInterrupt) as raised:
            native_control_step({},'capture_rpc',cancelled)
        self.assertIs(raised.exception,control)


class OrdinarySendUncertaintyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='send-uncertainty-')
        self.addCleanup(self.temp.cleanup)
        self.journal=Journal(Path(self.temp.name)/'journal.sqlite')
        self.addCleanup(self.journal.close_thread)
        self.bridge=Bridge.__new__(Bridge);self.bridge.journal=self.journal
        self.bridge.resolve_launch_native=lambda row:(row['native_id'],None)
        self.calls=[]
        def native(*args,**kwargs):
            self.calls.append((args,kwargs))
            raise subprocess.TimeoutExpired('synthetic owned send',60)
        self.bridge.native=native
        with self.journal.db:
            self.journal.db.execute('INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive) VALUES(?,?,?,?,?,?,?,?,?)',
                ('op','sender',7,'digest',self.temp.name,'task-hub2-sender','11111111-2222-4333-8444-555555555555','running',1))
        self.command={'id':'send-once','session_id':'sender','epoch':7,'kind':'send','text':'synthetic owned input'}
        self.negative={'error':'command_outcome_uncertain','reason':'command_outcome_uncertain'}

    def dispatch(self):
        frames=[]
        class Socket:
            def send(inner,value):
                with sqlite3.connect(self.journal.path) as db:
                    self.assertEqual(db.execute('SELECT state FROM commands WHERE id=?',(self.command['id'],)).fetchone()[0],'done')
                frames.append(json.loads(value))
        self.bridge.dispatch({'type':'session.command','command':self.command},Socket(),None)
        return frames

    def test_post_begin_native_exception_settles_negative_once_and_retains_custody(self):
        frames=self.dispatch();self.assertEqual(len(frames),1)
        frame=frames[0]
        self.assertEqual(frame,{'type':'host.error','stage':'host_command','reason':'command_outcome_uncertain',
            'session_id':'sender','message_id':'send-once','epoch':7,'operation_id':'op',
            'native_id':'11111111-2222-4333-8444-555555555555','command_kind':'send','command_state':'done'})
        self.assertEqual(self.dispatch(),frames)
        self.assertEqual(len([c for c in self.calls if c[0][0]=='send']),1)
        row=self.journal.db.execute('SELECT * FROM commands').fetchone()
        self.assertEqual(row['state'],'done');self.assertEqual(json.loads(row['result']),self.negative)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        launch=self.journal.db.execute('SELECT state,native_id FROM launches').fetchone()
        self.assertEqual(launch['state'],'running');self.assertEqual(launch['native_id'],frame['native_id'])
        self.assertNotIn('delivery',frame);self.assertNotIn('stopped',frame)

    def test_executing_replay_settles_without_effect_and_keeps_digest_stop_fences(self):
        from agent_hub_host.native_launch import canonical
        digest=hashlib.sha256(canonical(self.command).encode()).hexdigest()
        with self.journal.db:self.bridge.begin_command(self.command['id'],digest)
        self.assertEqual(self.dispatch()[0]['command_state'],'done')
        for changed in ({'text':'foreign'},{'epoch':8},{'kind':'stop'}):
            with self.assertRaisesRegex(ValueError,'command_id_conflict'):
                self.bridge.command({**self.command,**changed})
        stop={**self.command,'id':'uncertain-stop','kind':'stop'}
        with self.journal.db:self.bridge.begin_command(stop['id'],hashlib.sha256(canonical(stop).encode()).hexdigest())
        with self.assertRaisesRegex(RuntimeError,'command_outcome_uncertain'):self.bridge.command(stop)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)

    def test_lost_error_event_replays_without_normal_ack_or_finish_poison(self):
        class LostSocket:
            def send(inner,value):raise OSError('synthetic lost socket')
        with self.assertRaises(OSError):
            self.bridge.dispatch({'type':'session.command','command':self.command},LostSocket(),None)
        self.assertEqual(self.journal.db.execute('SELECT state FROM commands').fetchone()[0],'done')
        self.assertEqual(self.dispatch()[0]['reason'],'command_outcome_uncertain')
        self.assertEqual(self.dispatch()[0]['reason'],'command_outcome_uncertain')
        self.assertEqual(len([c for c in self.calls if c[0][0]=='send']),1)
        client=FakeClient();self.journal.flush(client)
        self.assertEqual(client.calls,[])
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox_dead_letters').fetchone()[0],0)

    def test_pre_begin_epoch_headless_and_missing_launch_refusals_emit_no_receipt(self):
        with self.assertRaisesRegex(ValueError,'command_fence_conflict'):
            self.bridge.command({**self.command,'epoch':8})
        with self.assertRaisesRegex(ValueError,'command_fence_conflict'):
            self.bridge.command({**self.command,'session_id':'foreign'})
        self.journal.db.execute('UPDATE launches SET interactive=0')
        with self.assertRaisesRegex(ValueError,'headless_send_refused'):self.bridge.command(self.command)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM commands').fetchone()[0],0)
        self.assertEqual(self.journal.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        self.assertEqual(self.calls,[])
