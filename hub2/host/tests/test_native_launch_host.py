"""Native launch adapter and provider home tests."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_hub_host import copilot_aplexer
from agent_hub_host import native_launch as nl
from agent_hub_host import provider_home as ph


class WindowsEngineTest(unittest.TestCase):
    def test_bare_engine_resolves_to_the_cmd_shim_on_windows_only(self):
        with mock.patch.object(nl.os, 'name', 'nt'), \
                mock.patch.object(nl.shutil, 'which', return_value='C:\\npm\\claude.cmd') as which:
            self.assertEqual(nl.resolve_windows_program('claude', {'PATH': 'C:\\npm'}), 'C:\\npm\\claude.cmd')
            which.assert_called_once_with('claude', path='C:\\npm')
            self.assertEqual(nl.resolve_windows_program('C:\\x\\claude.exe'), 'C:\\x\\claude.exe')
        with mock.patch.object(nl.os, 'name', 'nt'), mock.patch.object(nl.shutil, 'which', return_value=None):
            self.assertEqual(nl.resolve_windows_program('claude'), 'claude')
        with mock.patch.object(nl.os, 'name', 'posix'), mock.patch.object(nl.shutil, 'which', return_value='/bin/claude'):
            self.assertEqual(nl.resolve_windows_program('claude'), 'claude')

    def test_codex_is_advertised_on_windows_when_installed(self):
        launcher = nl.NativeLauncher({})
        route = {'provider': 'codex'}
        with mock.patch.object(nl.os, 'name', 'nt'):
            with mock.patch.object(nl.shutil, 'which', return_value='C:\\npm\\codex.cmd'):
                self.assertTrue(launcher._codex_advertisable(route))
            with mock.patch.object(nl.shutil, 'which', return_value=None):
                self.assertFalse(launcher._codex_advertisable(route))


class AdapterArgvTest(unittest.TestCase):
    def test_zai_route_pins_harness_flags_and_model(self):
        argv = nl.adapter_argv('zai', 'goal-text', 'glm-5.3-flash')
        self.assertEqual(argv[0], 'zcodex')
        self.assertIn('--dangerously-bypass-approvals-and-sandbox', argv)
        self.assertIn('--model', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'glm-5.3-flash')
        self.assertIn('--disable', argv)
        self.assertEqual(argv[-1], 'goal-text')

    def test_go_route_pins_approved_subscription_model(self):
        argv = nl.adapter_argv('go', 'goal-text', None)
        self.assertEqual(argv[0], 'opencode')
        self.assertIn(nl.OPENCODE_MODEL, argv)
        with self.assertRaises(ValueError):
            nl.adapter_argv('go', 'goal-text', 'other/model')

    def test_glm_model_never_leaves_zai_route(self):
        with self.assertRaises(ValueError):
            nl.adapter_argv('codex', 'goal', 'glm-5.3-flash')
        with self.assertRaises(ValueError):
            nl.adapter_argv('go', 'goal', 'glm-5.3-flash')

    def test_claude_headless_shape(self):
        argv = nl.adapter_argv('claude', 'goal-text', 'sonnet')
        self.assertEqual(argv[0], 'claude')
        self.assertIn('--dangerously-skip-permissions', argv)
        self.assertIn('-p', argv)

    def test_fable_alias_matches_full_model_id(self):
        # Hub policy uses the short `fable` alias while the managed binary
        # smoke and some aplexer versions report `claude-fable-5-2`.
        self.assertTrue(nl.same_native_model('fable', 'fable'))
        self.assertTrue(nl.same_native_model('claude-fable-5-2', 'claude-fable-5-2'))
        self.assertTrue(nl.same_native_model('fable', 'claude-fable-5-2'))
        self.assertTrue(nl.same_native_model('claude-fable-5-2', 'fable'))
        self.assertFalse(nl.same_native_model('fable', 'sonnet'))
        self.assertFalse(nl.same_native_model('claude-fable-5-2', 'sonnet'))
        self.assertTrue(nl.same_native_model('claude-opus-5-6', 'opus'))
        self.assertFalse(nl.same_native_model('claude-opus-5-5', 'opus'))

    def test_claude_aliases_launch_the_exact_ids_of_the_model_map(self):
        # An alias means whatever the installed binary was built with: `opus`
        # is 5.5 in Claude Code 2.1.322. The launch must carry the exact id.
        import re
        root = Path(__file__).resolve().parents[3]
        seed = dict(re.findall(r"seed\('([a-z-]+)', '([^']+)', 'claude'", (root / 'hub2/src/model-map.ts').read_text()))
        self.assertEqual(seed.pop('haiku'), 'claude-haiku-5-5')
        self.assertEqual(nl.CLAUDE_MODEL_IDS, seed)
        contract = (root / 'host/agent_hub_host/model_contract.py').read_text()
        self.assertIn('CLAUDE_MODEL_IDS = ' + repr(nl.CLAUDE_MODEL_IDS), contract)
        for alias, exact in seed.items():
            argv = nl.adapter_argv('claude', 'goal', alias)
            self.assertEqual(argv[argv.index('--model') + 1], exact)
            interactive = nl.interactive_argv('claude', argv, 'goal', model=alias, effort='medium')
            self.assertEqual(interactive[interactive.index('--model') + 1], exact)

    def test_copilot_route_uses_allow_all_and_model(self):
        # Intake t4448u AC3: copilot is a native review fallback when other
        # engines are exhausted (latest sonnet generation, medium effort).
        argv = nl.adapter_argv('copilot', 'goal-text', 'claude-sonnet-5.6')
        self.assertEqual(argv[0], 'copilot')
        self.assertIn('-p', argv)
        self.assertEqual(argv[argv.index('-p') + 1], 'goal-text')
        self.assertIn('--allow-all-tools', argv)
        self.assertIn('--model', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'claude-sonnet-5.6')

    def test_copilot_task_through_aplexer_wrapper(self):
        prompt = 'Verify "two words" and return a verdict.\nKeep this line.'
        for effort in ('medium', None):
            with self.subTest(effort=effort), tempfile.TemporaryDirectory() as workspace:
                spec = dict(workspace=workspace, model='claude-sonnet-5.6', effort=effort, timeout_seconds=60)
                cmd = nl.NativeLauncher({}).profile_command('verify', spec, {'provider': 'copilot'}, prompt)
                goal = Path(cmd[cmd.index('--prompt-file') + 1]).read_text(encoding='utf-8')
                args = [v.split('=', 1)[1] for v in cmd if v.startswith('--engine-arg=')]
                expected = ['--model', 'claude-sonnet-5.6', '-s']
                if effort:
                    expected += ['--reasoning-effort', 'medium']
                self.assertEqual(args, expected)
                tools = '--allow-all-tools'
                # aplexer concatenates task_argv, skip_permissions_argv and
                # engine args, then appends the verbatim prompt from the file.
                for task, permissions, extra in [
                    (['-s'], [tools], []),                   # installed config
                    (['-p'], [tools], []),                   # original regression
                    ([tools], ['-p'], []),
                    (['-p', tools], [], ['-p', tools]),     # mixed versions
                    (['-s'], [], [tools, '-p']),
                    (['--silent'], ['-p', tools], ['-p']),
                    (['-p'], [], []),                        # --no-skip-permissions
                ]:
                    with self.subTest(task=task, permissions=permissions, extra=extra):
                        raw = [*task, *permissions, *extra, *args, goal]
                        native = ['copilot', '-p', prompt]
                        if tools in task + permissions + extra:
                            native.append(tools)
                        native += ['-s', '--model', 'claude-sonnet-5.6']
                        if effort:
                            native += ['--reasoning-effort', 'medium']
                        with patch.object(sys, 'argv', ['copilot-aplexer', *raw]), patch.object(os, 'execvp') as execute:
                            copilot_aplexer.main('/bin/copilot')
                        execute.assert_called_once_with('/bin/copilot', native)
                        self.assertEqual(copilot_aplexer.copilot_argv(native[1:]), native)

    def test_copilot_wrapper_keeps_flag_like_prompt_verbatim(self):
        for prompt in ('-p', '--allow-all-tools', '--model with spaces'):
            self.assertEqual(copilot_aplexer.copilot_argv(['-p', '--allow-all-tools', '-s', prompt]),
                             ['copilot', '-p', prompt, '--allow-all-tools', '-s'])
        with self.assertRaisesRegex(ValueError, 'missing prompt'):
            copilot_aplexer.copilot_argv([])

    def test_copilot_headless_effort_and_interactive(self):
        headless = nl.adapter_argv('copilot', 'goal-text', 'claude-sonnet-5.6')
        argv = nl.headless_effort_argv('copilot', headless, 'medium')
        self.assertIn('--reasoning-effort', argv)
        self.assertEqual(argv[argv.index('--reasoning-effort') + 1], 'medium')
        with_output = nl._headless_insert_flags('copilot', argv, nl.HEADLESS_OUTPUT_FLAGS['copilot'])
        self.assertEqual(with_output, ['copilot', '-p', 'goal-text', '--allow-all-tools', '--model',
                                       'claude-sonnet-5.6', '--reasoning-effort', 'medium', '-s'])
        interactive = nl.interactive_argv('copilot', headless, 'goal-text', model='claude-sonnet-5.6', effort='medium')
        self.assertIn('-i', interactive)
        self.assertEqual(interactive[interactive.index('-i') + 1], 'goal-text')
        self.assertIn('--reasoning-effort', interactive)


class EffortAndInteractiveTest(unittest.TestCase):
    def test_go_interactive_matches_native_mini_flag_contract(self):
        import argparse
        # Native Mini usage from the owned Nov14 failure + independent mini
        # --help: no --format/--json. This schema is independent of our builder.
        parser = argparse.ArgumentParser(allow_abbrev=False, exit_on_error=False)
        for option in ('--standalone', '--continue', '--fork', '--replay', '--no-replay', '--wizard'):
            parser.add_argument(option, action='store_true')
        for option in ('--server', '--session', '--model', '--agent', '--prompt'):
            parser.add_argument(option)
        parser.add_argument('--replay-limit', type=int)
        prompt = 'Read the tracked README; preserve literal --format json and Unicode \u03bb.'
        headless = nl.adapter_argv('go', prompt, nl.OPENCODE_MODEL)
        argv = nl.interactive_argv('go', headless, prompt, model=nl.OPENCODE_MODEL)
        self.assertEqual(argv[:2], ['opencode', 'mini'])
        parsed, unknown = parser.parse_known_args(argv[2:])
        self.assertEqual(unknown, [], 'actual Mini refuses unknown flags and positionals')
        self.assertTrue(parsed.standalone)
        self.assertEqual(parsed.model, nl.OPENCODE_MODEL)
        self.assertEqual(parsed.prompt, prompt)
        self.assertNotIn('--auto', argv)
        # Conversion must not mutate the source headless argv in place.
        self.assertEqual(headless, nl.adapter_argv('go', prompt, nl.OPENCODE_MODEL))

    def test_go_mini_conversion_preserves_headless_json_and_other_providers(self):
        prompt = 'Read the tracked file'
        base = nl.adapter_argv('go', prompt, nl.OPENCODE_MODEL)
        self.assertEqual(base, ['opencode', 'run', '--standalone', '--auto', '--format', 'json',
                                '--model', nl.OPENCODE_MODEL, prompt])
        nl.interactive_argv('go', base, prompt, model=nl.OPENCODE_MODEL)
        self.assertEqual(base[base.index('--format') + 1], 'json')
        with self.assertRaisesRegex(ValueError, 'interactive_effort_unsupported'):
            nl.interactive_argv('go', base, prompt, model=nl.OPENCODE_MODEL, effort='medium')
        with self.assertRaisesRegex(ValueError, 'native_goal_provider_unsupported'):
            nl.interactive_argv('go', base, prompt, model=nl.OPENCODE_MODEL, with_goal=True)

    def test_go_mini_refuses_unverified_inherited_output_shape(self):
        prompt = 'Read the tracked file'
        base = nl.adapter_argv('go', prompt, nl.OPENCODE_MODEL)
        absent = list(base); at = absent.index('--format'); del absent[at:at + 2]
        wrong = list(base); wrong[wrong.index('--format') + 1] = 'text'
        duplicate = [*base[:-1], '--format', 'json', prompt]
        for argv in (absent, wrong, duplicate):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, 'interactive_adapter_shape_unverified'):
                nl.interactive_argv('go', argv, prompt, model=nl.OPENCODE_MODEL)

    def test_aplexer_prompt_flattens_windows_line_breaks_only(self):
        prompt = 'First line\r\n\r\nSecond line\nThird line'
        self.assertEqual(nl.aplexer_prompt(prompt, windows=True), 'First line Second line Third line')
        self.assertEqual(nl.aplexer_prompt(prompt, windows=False), prompt)

    def test_command_effort_accepts_aplexer_normalized_config(self):
        self.assertEqual(nl.command_effort(['codex', 'exec', '-c', 'model_reasoning_effort=medium']), 'medium')

    def test_command_effort_keeps_json_and_rejects_unknown_bare_values(self):
        self.assertEqual(nl.command_effort(['codex', 'exec', '-c', 'model_reasoning_effort="medium"']), 'medium')
        self.assertIsNone(nl.command_effort(['codex', 'exec', '-c', 'model_reasoning_effort=unverified']))

    def test_headless_effort_codex_maps_max_to_xhigh(self):
        base = nl.adapter_argv('zai', 'goal', 'glm-5.3-flash')
        argv = nl.headless_effort_argv('zai', base, 'max')
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        self.assertEqual(argv[-1], 'goal')

    def test_headless_effort_claude(self):
        base = nl.adapter_argv('claude', 'goal', 'sonnet')
        argv = nl.headless_effort_argv('claude', base, 'high')
        self.assertEqual(argv[argv.index('--effort') + 1], 'high')

    def test_headless_effort_antigravity_neon(self):
        base = ['agy', '--model', 'gemini-pro-orchestrator-neon', '--dangerously-skip-permissions', '-p', 'goal']
        # agy rejects --effort for the orchestrator, so none is passed.
        self.assertEqual(nl.headless_effort_argv('antigravity', base, 'medium'), base)
        # Effort baked into the model name (neon family, intake 4b6f6d3f): the
        # policy effort is nominal, so no redundant --effort flag is passed.
        xhigh = ['agy', '--model', 'gemini-4-neon-xhigh', '-p', 'goal']
        self.assertEqual(nl.headless_effort_argv('antigravity', xhigh, 'max'), xhigh)
        med = ['agy', '--model', 'gemini-4-neon-medium', '-p', 'goal']
        self.assertEqual(nl.headless_effort_argv('antigravity', med, 'medium'), med)
        argon = ['agy', '--model', 'gemini-4-argon-medium', '-p', 'goal']
        self.assertEqual(nl.headless_effort_argv('antigravity', argon, 'medium'), argon)

    def test_headless_effort_antigravity_orchestrator_profile_route_has_no_effort(self):
        # The profile/task-run path builds --engine-arg flags from a model-only argv.
        orch = nl.headless_effort_argv('antigravity', ['--model', 'gemini-pro-orchestrator-neon', 'prompt'], 'medium')
        self.assertNotIn('--effort', orch)
        med = nl.headless_effort_argv('antigravity', ['--model', 'gemini-4-neon-medium', 'prompt'], 'medium')
        self.assertNotIn('--effort', med)
        argon = nl.headless_effort_argv('antigravity', ['--model', 'gemini-4-argon-medium', 'prompt'], 'medium')
        self.assertNotIn('--effort', argon)

    def test_antigravity_effort_capability_table(self):
        # Intake 4b6f6d3f AC2: agy rejects --effort for argon-medium and for any
        # model whose effort is baked into its name; the flag is omitted there.
        self.assertFalse(nl.antigravity_effort_supported('gemini-4-argon-medium'))
        self.assertFalse(nl.antigravity_effort_supported('gemini-pro-orchestrator-argon'))
        self.assertEqual(nl.headless_effort_argv('antigravity', ['--model', 'gemini-pro-orchestrator-argon', 'prompt'], 'medium'),
                         ['--model', 'gemini-pro-orchestrator-argon', 'prompt'])
        self.assertFalse(nl.antigravity_effort_supported('gemini-pro-orchestrator-neon'))
        for model in ('gemini-4-neon-medium', 'gemini-4-neon-xhigh', 'gemini-4-hydrogen-medium',
                      'gemini-4-argon-low', 'GEMINI-4-NEON-MEDIUM'):
            self.assertFalse(nl.antigravity_effort_supported(model), model)
        self.assertTrue(nl.antigravity_effort_supported('gemini-4-unknown'))
        self.assertTrue(nl.antigravity_effort_supported(''))

    def test_interactive_removes_exec_and_keeps_model(self):
        base = nl.adapter_argv('zai', 'goal', 'glm-5.3-flash')
        argv = nl.interactive_argv('zai', base, 'goal', model='glm-5.3-flash', effort='medium')
        self.assertNotIn('exec', argv)
        self.assertNotIn('--json', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertEqual(argv[-1], 'goal')

    def test_goal_removes_prompt_from_argv(self):
        base = nl.adapter_argv('zai', 'goal', 'glm-5.3-flash')
        argv = nl.interactive_argv('zai', base, 'goal', model='glm-5.3-flash', with_goal=True)
        self.assertNotIn('goal', argv)

    def test_goal_requires_goal_capable_provider(self):
        base = nl.adapter_argv('go', 'goal', nl.OPENCODE_MODEL)
        with self.assertRaises(ValueError):
            nl.interactive_argv('go', base, 'goal', model=nl.OPENCODE_MODEL, with_goal=True)


class GoalNativeEngineTest(unittest.TestCase):
    def temporary_workspace(self):
        directory = Path(__file__).resolve().parents[3] / '.local/tmp'
        directory.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(dir=directory, prefix='native-goal-engine-')

    def goal_launch(self, provider, *, returned_engine=None, conflicting_proof=False):
        with self.temporary_workspace() as workspace:
            task_id = 'goal-native-engine'
            created = int(time.time() * 1000)
            captured = {}
            native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
            model = 'glm-5.3-flash' if provider == 'zai' else 'gpt-6.1-sol'
            spec = {'workspace': workspace, 'engine': 'codex', 'model': model,
                    'prompt': 'complete the exact scoped objective', 'interactive': True,
                    'with_goal': True, 'effort': 'medium', 'timeout_seconds': 600,
                    'provider_home': '/synthetic/private-provider', 'client': mock.Mock(),
                    'session_id': 'session-goal', 'operation_id': 'operation-goal', 'epoch': 1}
            prompt = nl.aplexer_prompt(spec['prompt'] + nl.FIRST_ACTION_INSTRUCTION.format(
                path=Path(workspace) / '.local' / ('first-action-' + task_id + '.json')))
            expected_child = nl.interactive_argv(provider, nl.adapter_argv(provider, prompt, model), prompt,
                                                 model=model, effort='medium', with_goal=True)
            if provider == 'codex':
                expected_child[0] = '/synthetic/launch-codex.sh'
            row = {}

            def runner(argv, **options):
                captured.update(argv=argv, options=options)
                # Match aplexer's actual contract: explicit argv does not imply
                # its engine; engine defaults to shell without --engine/profile.
                prefix = argv[:argv.index('--')]
                engine = prefix[prefix.index('--engine') + 1] if '--engine' in prefix else 'shell'
                child = argv[argv.index('--') + 1:]
                row.update(id=native_id, tag='task-' + task_id, workspace=workspace,
                           engine=returned_engine or engine, command=child,
                           created_at_ms=created, phase='running')
                return subprocess.CompletedProcess(argv, 0, json.dumps(row), '')

            adapter = nl.NativeLauncher({'private_provider_homes': True,
                                         'routes': {'codex': {'provider': provider}}}, runner=runner)
            proof = {'thread_id': 'synthetic-exact-thread'}
            original_goal_prompt = nl.goal_prompt

            def make_goal(*args):
                goal = original_goal_prompt(*args)
                captured['objective'] = goal
                proof['objective_hash'] = nl.objective_hash('conflicting goal' if conflicting_proof else goal)
                return goal
            delivery = {'id': native_id, 'delivery': {'engine': 'codex', 'ready': True,
                        'landed': True, 'submitted': True, 'status': 'submitted', 'sends': 1, 'enter_presses': 1}}
            with mock.patch.object(nl, 'goal_prompt', side_effect=make_goal), \
                 mock.patch.object(nl, 'session_binding', return_value={
                    'runtime_deadline': int(time.time() * 1000) + 500000}), \
                 mock.patch.object(nl, 'native_environment', return_value={'CODEX_HOME': '/synthetic/trusted-codex'}), \
                 mock.patch.object(adapter, 'status', side_effect=lambda *args, **kw: dict(row)), \
                 mock.patch.object(nl, 'goal_store', side_effect=[None, proof]) as store, \
                 mock.patch.object(adapter, 'native', return_value=subprocess.CompletedProcess([], 0, json.dumps(delivery), '')) as send, \
                 mock.patch.object(nl, 'codex_launch_wrapper', return_value=Path('/synthetic/launch-codex.sh')), \
                 mock.patch.object(adapter, 'record_evidence'):
                receipt = adapter.launch(task_id, spec)
            expected_goal = captured['objective']
            self.assertEqual(receipt['goal_registration'], proof)
            self.assertEqual(captured['argv'][captured['argv'].index('--') + 1:], expected_child)
            self.assertNotIn(expected_goal, expected_child, 'goal must use guarded send, not CLI prompt')
            self.assertIn('CODEX_HOME=/synthetic/trusted-codex', captured['argv'])
            self.assertNotIn('--profile', captured['argv'][:captured['argv'].index('--')])
            self.assertEqual(send.call_args.args[:3], ('send', native_id, '/goal ' + expected_goal))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(store.call_count, 2)
            return captured

    def test_codex_and_zai_goals_pin_native_codex_family_without_rewriting_child(self):
        for provider in ('codex', 'zai'):
            with self.subTest(provider=provider):
                captured = self.goal_launch(provider)
                prefix = captured['argv'][:captured['argv'].index('--')]
                self.assertEqual(prefix[prefix.index('--engine') + 1], 'codex')

    def test_shell_receipt_is_still_rejected_for_goal_registration(self):
        with self.assertRaisesRegex(RuntimeError, '^native_goal_provider_unsupported$'):
            self.goal_launch('codex', returned_engine='shell')

    def test_wrong_objective_proof_is_still_rejected(self):
        with self.assertRaisesRegex(RuntimeError, '^native_goal_objective_conflict$'):
            self.goal_launch('codex', conflicting_proof=True)



class ClaudeGoalConfigEnvironmentTests(unittest.TestCase):
    # Exact metadata-only resolver extracted from native Claude2.1.322 (Qt).
    NATIVE_RESOLVER = 'function Qt(e){return{globalConfig:nt(e||Bt(),".claude.json"),userSettings:nt(e||nt(Bt(),".claude"),"settings.json")}}'
    NODE_METADATA_TIMEOUT_SECONDS = 20

    def setUp(self):
        root=Path(__file__).resolve().parents[3]/'.local/tmp'
        root.mkdir(parents=True,exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=root,prefix='claude-config-root-')
        self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)/'home';self.home.mkdir(mode=0o700)
        self.workspace=Path(self.temp.name)/'workspace';self.workspace.mkdir(mode=0o700)
        self.launch_count=0
        (self.home/'.claude').mkdir(mode=0o700)
        (self.home/'.claude.json').write_text(json.dumps({'hasCompletedOnboarding':True}))
        (self.home/'.claude/.claude.json').write_text(json.dumps({'hasCompletedOnboarding':False}))

    def launch(self, inherited=None, private=None):
        self.launch_count+=1
        task_id='claude-config-root-'+str(self.launch_count)
        captured={}
        def runner(argv,**options):
            child=argv[argv.index('--')+1:]
            row={'id':'d6cf9872-8597-48a5-be64-990cdef4db31','tag':'task-'+task_id,
                 'workspace':str(self.workspace),'engine':'claude','command':child,
                 'created_at_ms':int(time.time()*1000),'phase':'running'}
            captured.update(argv=argv,options=options,row=row)
            return subprocess.CompletedProcess(argv,0,json.dumps(row),'')
        adapter=nl.NativeLauncher({'routes':{'claude':{'provider':'claude'}}},runner=runner,aplexer='synthetic-a')
        spec={'workspace':str(self.workspace),'engine':'claude','model':'sonnet','prompt':'synthetic goal',
              'interactive':True,'with_goal':True,'timeout_seconds':600,
              'session_id':'synthetic-session','operation_id':'synthetic-operation','epoch':1}
        if private:spec.update(provider_home='/synthetic/private-manifest',client=mock.Mock())
        binding={'runtime_deadline':int(time.time()*1000)+500000,'engine_binary_path':'/synthetic/private/claude'}
        with mock.patch.dict(os.environ,{'HOME':str(self.home),'USERPROFILE':str(self.home)}), \
                mock.patch.object(Path,'home',return_value=self.home), \
                mock.patch.object(nl,'session_binding',return_value=binding), \
                mock.patch.object(nl,'native_environment',return_value=private or {}), \
                mock.patch.object(adapter,'register_goal',return_value={'status':'active'}) as register:
            os.environ.pop('CLAUDE_CONFIG_DIR',None)
            if inherited is not None:os.environ['CLAUDE_CONFIG_DIR']=inherited
            adapter.launch(task_id,spec)
        args=captured['argv'];prefix=args[:args.index('--')]
        pairs=dict(prefix[i+1].split('=',1) for i,arg in enumerate(prefix[:-1]) if arg=='--env')
        captured.update(child_env=pairs,reader_root=register.call_args.kwargs['claude_config_dir'])
        captured['effective_env']={**captured['options']['env'],**pairs}  # Maintained builtin engine env is empty.
        self.assertNotIn('--env-unset',prefix)  # Not an aplexer start option.
        return captured

    def resolve_native_metadata(self, config_dir):
        # Runs only the extracted pure resolver against owned synthetic metadata;
        # no native provider CLI, login, auth file or real configuration is read.
        script=('const nt=require("node:path").join;const Bt=()=>process.argv[1];'+self.NATIVE_RESOLVER+
                ';const paths=Qt(process.argv[2]||undefined);let onboarding=false;'
                'try{onboarding=JSON.parse(require("node:fs").readFileSync(paths.globalConfig,"utf8")).hasCompletedOnboarding===true}'
                'catch(e){if(e.code!=="ENOENT")throw e}process.stdout.write(JSON.stringify({...paths,onboarding}));')
        # A cold Node start can exceed five seconds on a busy CI runner. Keep a
        # finite fixture-only budget, with captured output in any timeout failure.
        try:
            done=subprocess.run(['node','-e',script,str(self.home),config_dir or ''],capture_output=True,text=True,
                                check=True,timeout=self.NODE_METADATA_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as error:
            self.fail(f'Node metadata resolver exceeded {error.timeout}s; stdout={error.stdout!r}; stderr={error.stderr!r}')
        return json.loads(done.stdout)

    def test_absent_and_empty_local_values_preserve_native_onboarding_default(self):
        explicit_default=self.resolve_native_metadata(str(self.home/'.claude'))
        self.assertFalse(explicit_default['onboarding'])
        self.assertEqual(explicit_default['globalConfig'],str(self.home/'.claude/.claude.json'))
        for inherited in (None,''):
            with self.subTest(inherited=inherited):
                captured=self.launch(inherited)
                self.assertNotIn('CLAUDE_CONFIG_DIR',captured['child_env'])
                self.assertNotIn('CLAUDE_CONFIG_DIR',captured['options']['env'])
                metadata=self.resolve_native_metadata(captured['effective_env'].get('CLAUDE_CONFIG_DIR'))
                self.assertTrue(metadata['onboarding'])
                self.assertEqual(metadata['globalConfig'],str(self.home/'.claude.json'))
                self.assertEqual(metadata['userSettings'],str(self.home/'.claude/settings.json'))
                self.assertEqual(captured['reader_root'],str(self.home/'.claude'))

    def test_nonempty_explicit_and_private_home_overrides_pin_same_child_and_reader(self):
        explicit=str(self.home/'explicit override')
        trusted=str(self.home/'trusted private/.claude')
        for inherited,private,expected in [(explicit,None,explicit),
                (explicit,{'HOME':str(self.home/'trusted private'),'CLAUDE_CONFIG_DIR':trusted},trusted)]:
            with self.subTest(private=private):
                captured=self.launch(inherited,private)
                self.assertEqual(captured['child_env']['CLAUDE_CONFIG_DIR'],expected)
                self.assertEqual(captured['effective_env']['CLAUDE_CONFIG_DIR'],expected)
                self.assertEqual(captured['reader_root'],expected)
                if private:self.assertEqual(captured['child_env']['HOME'],private['HOME'])
                metadata=self.resolve_native_metadata(expected)
                self.assertEqual(metadata['globalConfig'],str(Path(expected)/'.claude.json'))
                self.assertEqual(metadata['userSettings'],str(Path(expected)/'settings.json'))

    def test_unresolved_custom_engine_root_does_not_prove_a_goal_at_default_reader(self):
        from datetime import datetime,timezone
        import re
        captured=self.launch()
        row=captured['row'];thread=nl.claude_goal.conversation_id(row['command'])
        injected=self.home/'custom-engine-config'
        path=injected/'projects'/re.sub(r'[^A-Za-z0-9]','-',row['workspace'])/(thread+'.jsonl')
        path.parent.mkdir(parents=True)
        event={'type':'attachment','isSidechain':False,'sessionId':thread,'cwd':row['workspace'],
               'timestamp':datetime.now(timezone.utc).isoformat(),
               'attachment':{'type':'goal_status','met':False,'sentinel':True,'condition':'synthetic goal'}}
        path.write_text(json.dumps(event)+'\n')
        self.assertEqual(nl.claude_goal.goal_store(row,injected,thread,nl.objective_hash)['status'],'active')
        self.assertIsNone(nl.claude_goal.goal_store(row,captured['reader_root'],thread,nl.objective_hash))


class FirstActionTest(unittest.TestCase):
    def start_record(self, tmp):
        return {'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                'workspace': str(tmp), 'command': ['zcodex', 'exec', '--model', 'glm-5.3-flash'],
                'phase': 'starting', 'schema_version': 1, 'created_at_ms': int(time.time() * 1000) - 1000}

    def whoami(self, tmp, **overrides):
        record = self.start_record(tmp)
        whoami = {'id': record['id'], 'tag': record['tag'], 'workspace': record['workspace'],
                  'command': record['command'], 'phase': 'working', 'schema_version': 2,
                  'worker_pid': os.getpid() + 1, 'updated_at_ms': record['created_at_ms'] + 500,
                  'boot_id': 'x'}
        whoami.update(overrides)
        return record, whoami

    def test_genuine_whoami_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            record, whoami = self.whoami(tmp)
            path = Path(tmp) / 'fa.json'
            path.write_text(json.dumps(whoami))
            os.utime(path, (time.time(), time.time()))
            self.assertTrue(nl.validate_first_action(str(path), record, time.time() - 1))

    def test_start_record_clone_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            record, _ = self.whoami(tmp)
            clone = dict(record, phase='working', worker_pid=os.getpid() + 1, extra='x')
            path = Path(tmp) / 'fa.json'
            path.write_text(json.dumps(clone))
            os.utime(path, (time.time(), time.time()))
            self.assertFalse(nl.validate_first_action(str(path), record, time.time() - 1))

    def test_identity_and_phase_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            record, whoami = self.whoami(tmp)
            path = Path(tmp) / 'fa.json'
            path.write_text(json.dumps(whoami | {'id': 'other-id'}))
            os.utime(path, (time.time(), time.time()))
            self.assertFalse(nl.validate_first_action(str(path), record, time.time() - 1))
            path.write_text(json.dumps(whoami | {'phase': 'exited'}))
            self.assertFalse(nl.validate_first_action(str(path), record, time.time() - 1))

    def test_missing_fields_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            record, whoami = self.whoami(tmp)
            path = Path(tmp) / 'fa.json'
            path.write_text(json.dumps({k: v for k, v in whoami.items() if k != 'worker_pid'}))
            os.utime(path, (time.time(), time.time()))
            self.assertFalse(nl.validate_first_action(str(path), record, time.time() - 1))


class RetirementOriginTest(unittest.TestCase):
    def evidence(self, tmp):
        sid = '11111111-2222-4333-8444-555555555555'
        nid = '22222222-3333-4444-8555-666666666666'
        workspace = str(Path(tmp)/'original')
        expected = {'session_id': sid, 'native_id': nid, 'operation_id': 'operation:0', 'epoch': 231,
                    'digest': 'a'*64, 'tag': 'task-hub2-'+sid, 'workspace': workspace}
        manifest = Path(workspace)/'.local'/('launch-hub2-'+sid+'.json')
        manifest.parent.mkdir(parents=True, mode=0o700)
        state = Path(tmp)/'native'
        tombstone = state/'retired-sessions'/nid/'tombstone.json'
        tombstone.parent.mkdir(parents=True, mode=0o700)
        now = int(time.time()*1000)
        launch = {'task_id': 'hub2-'+sid, 'session_id': nid, 'tag': expected['tag'], 'workspace': workspace,
                  'created_at_ms': now-2000, 'native_started_at': (now-1000)/1000}
        retired = {'id': nid, 'tag': expected['tag'], 'workspace': str(Path(tmp)/'moved'), 'created_at_ms': now-2000,
                   'cause': 'finished', 'containment_empty': True, 'exit': {'code': 127, 'signal': None, 'exited_at_ms': now},
                   'finished_at_ms': now}
        for path, value in ((manifest, launch), (tombstone, retired)):
            path.write_text(json.dumps(value)); path.chmod(0o600)
        adapter = nl.NativeLauncher({'aplexer_state_dir': str(state)})
        return adapter, expected, manifest, tombstone, launch, retired

    def test_legacy_origin_requires_exact_birth_positive_exit_and_preserves_live_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter, expected, manifest, tombstone, launch, retired = self.evidence(tmp)
            self.assertIsNone(adapter.retired(expected['native_id'], expected))
            value = adapter.retired_origin(expected['native_id'], expected)
            self.assertEqual(value['exit']['code'], 127)
            self.assertEqual(value['workspace'], expected['workspace'])
            self.assertEqual(value['retirement_origin']['observed_workspace'], retired['workspace'])
            self.assertNotIn('first_action', value)
            # A legacy manifest has no fabricated direct attempt fields.
            self.assertNotIn('epoch', launch)

    def test_invalid_retirement_or_launch_never_qualifies(self):
        changes = [('retired', {'created_at_ms': 1}), ('retired', {'tag': 'other'}),
            ('retired', {'id': '00000000-0000-4000-8000-000000000000'}),
            ('retired', {'containment_empty': False}), ('retired', {'cause': 'forgotten'}),
            ('retired', {'exit': {}}), ('retired', {'finished_at_ms': 1}),
            ('retired', {'finished_at_ms': int(time.time()*1000)+60000}),
            ('retired', {'created_at_ms': True}), ('launch', {'workspace': '/foreign'}),
            ('launch', {'session_id': 'other'}), ('launch', {'tag': 'other'}),
            ('launch', {'native_started_at': float('nan')}), ('launch', {'created_at_ms': None}),
            ('launch', {'operation_id': 'other'}), ('launch', {'epoch': 230}),
            ('launch', {'epoch': 232}), ('launch', {'digest': 'b'*64})]
        for target, patch in changes:
            with self.subTest(target=target, patch=patch), tempfile.TemporaryDirectory() as tmp:
                adapter, expected, manifest, tombstone, launch, retired = self.evidence(tmp)
                value = launch if target == 'launch' else retired
                value.update(patch)
                (manifest if target == 'launch' else tombstone).write_text(json.dumps(value))
                self.assertIsNone(adapter.retired_origin(expected['native_id'], expected))

    def test_invalid_expected_attempt_and_foreign_owner_are_unknown(self):
        for field, value in [('session_id', 'foreign'), ('epoch', True), ('epoch', 0),
                             ('digest', 'invalid'), ('operation_id', ''), ('workspace', 'relative')]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                adapter, expected, _, _, _, _ = self.evidence(tmp)
                expected[field] = value
                self.assertIsNone(adapter.retired_origin(expected['native_id'], expected))
        with tempfile.TemporaryDirectory() as tmp:
            adapter, expected, _, _, _, _ = self.evidence(tmp)
            with patch.object(nl.os, 'geteuid', return_value=os.geteuid()+1):
                self.assertIsNone(adapter.retired_origin(expected['native_id'], expected))

    def test_private_reader_refuses_unsafe_duplicate_and_blocking_files(self):
        for target in ('manifest', 'tombstone'):
            for fault in ('group_file','group_parent','symlink','hardlink','fifo','duplicate','nested_duplicate','oversize','metadata_oversize','truncated','ancestor_link'):
                with self.subTest(target=target, fault=fault), tempfile.TemporaryDirectory() as tmp:
                    adapter, expected, manifest, tombstone, launch, retired = self.evidence(tmp)
                    path = manifest if target == 'manifest' else tombstone
                    if fault == 'group_file': path.chmod(0o660)
                    elif fault == 'group_parent': path.parent.chmod(0o770)
                    elif fault == 'symlink':
                        copy = path.with_suffix('.original'); path.rename(copy); path.symlink_to(copy)
                    elif fault == 'hardlink': os.link(path, path.with_suffix('.link'))
                    elif fault == 'fifo': path.unlink(); os.mkfifo(path, 0o600)
                    elif fault == 'ancestor_link':
                        directory = path.parent; moved = directory.with_name(directory.name+'-moved'); directory.rename(moved); directory.symlink_to(moved, target_is_directory=True)
                    elif fault == 'duplicate': path.write_text('{"id":"first","id":"second"}')
                    elif fault == 'nested_duplicate': path.write_text('{"exit":{"code":127,"code":0}}')
                    elif fault == 'oversize': path.write_text(' '*1100000)
                    elif fault == 'metadata_oversize': path.write_text(json.dumps({**(launch if target == 'manifest' else retired), 'extra': 'x'*65536}))
                    elif fault == 'truncated': path.write_text('{')
                    self.assertIsNone(adapter.retired_origin(expected['native_id'], expected))


class TombstoneTest(unittest.TestCase):
    def tombstone(self, tmp, native_id='D6CF9872-8597-48A5-BE64-990CDEF4DB31', output=None, meta=None, **overrides):
        base = {'id': native_id, 'tag': 'task-t1', 'workspace': str(tmp), 'cause': 'finished',
                'exit': {'code': 0, 'signal': None}, 'containment_empty': True,
                'deadline_ms': 1000, 'deadline_exceeded': False}
        if output is not None:
            base['output'] = output
        if meta is not None:
            base['meta'] = meta
        base.update(overrides)
        directory = Path(tmp) / '.local' / 'state' / 'aplexer' / 'retired-sessions' / native_id.lower()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'tombstone.json'
        path.write_text(json.dumps(base))
        return str(Path(tmp) / '.local' / 'state' / 'aplexer'), base

    def test_unmanaged_stop_deleted_or_recreated_workspace_uses_only_exact_positive_tombstone(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = str(Path(tmp) / 'gone')
            native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
            exit_info = {'code': 0, 'signal': None, 'exited_at_ms': round(time.time()*1000)-1000}
            state_dir, _ = self.tombstone(tmp, native_id=native_id, workspace=workspace + ' (deleted)', exit=exit_info)
            calls = []
            def runner(*args, **kw):
                calls.append(args)
                raise AssertionError('no live native call for positive retirement')
            adapter = nl.NativeLauncher({'routes': {}, 'aplexer_state_dir': state_dir}, runner=runner)
            command = {'kind': 'stop', 'native_id': native_id,
                       'identity': {'id': native_id, 'tag': 'task-t1', 'workspace': workspace},
                       'deadline_ms': round(time.time()*1000)+60000}
            for recreated in (False, True):
                if recreated:
                    Path(workspace).mkdir()
                result = adapter.native_control(command)
                self.assertTrue(result['stopped'])
                self.assertEqual(result['evidence']['workspace'], workspace)
                self.assertEqual(result['evidence']['source'], 'aplexer_retirement')
            self.assertEqual(calls, [])
            with self.assertRaisesRegex(RuntimeError, 'workspace_unavailable'):
                adapter.native_control({**command, 'identity': {**command['identity'], 'workspace': str(Path(tmp)/'other')}})
            self.assertEqual(calls, [])

    def test_unmanaged_stop_absence_never_proves_exit_and_capture_does_not_guess_deleted_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = str(Path(tmp) / 'gone')
            calls = []
            adapter = nl.NativeLauncher({'routes': {}, 'aplexer_state_dir': tmp}, runner=lambda *a, **k: calls.append(a))
            for kind in ('stop', 'capture'):
                with self.assertRaisesRegex(RuntimeError, 'workspace_unavailable'):
                    adapter.native_control({'kind': kind, 'native_id': 'd6cf9872-8597-48a5-be64-990cdef4db31',
                        'identity': {'tag': 'peer', 'workspace': workspace}, 'deadline_ms': round(time.time()*1000)+60000})
            self.assertEqual(calls, [])

    def test_read_verify_and_native_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, document = self.tombstone(tmp)
            read = nl.read_tombstone(document['id'], state_dir=state_dir)
            self.assertEqual(read['id'].lower(), document['id'].lower())
            valid, _ = nl.verify_tombstone(read, document['id'], 'task-t1', tmp)
            self.assertTrue(valid)
            adapter = nl.NativeLauncher({'routes': {}, 'aplexer_state_dir': state_dir}, runner=lambda *a, **k: None)
            result = adapter.retired(document['id'], {'tag': 'task-t1', 'workspace': tmp})
            self.assertIsNotNone(result)
            self.assertEqual(result['exit']['code'], 0)
            self.assertTrue(result['containment_empty'])
            self.assertEqual(result['retirement'], 'verified_finished')

    def test_identity_and_containment_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, document = self.tombstone(tmp)
            adapter = nl.NativeLauncher({'routes': {}, 'aplexer_state_dir': state_dir}, runner=lambda *a, **k: None)
            self.assertIsNone(adapter.retired(document['id'], {'tag': 'other', 'workspace': tmp}))
            self.tombstone(tmp, containment_empty=False)
            self.assertIsNone(adapter.retired(document['id'], {'tag': 'task-t1', 'workspace': tmp}))

    def test_deleted_workspace_retirement_requires_exact_positive_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / 'work'
            native_id = 'D6CF9872-8597-48A5-BE64-990CDEF4DB31'
            deleted = str(workspace) + ' (deleted)'
            exit_info = {'code': 0, 'signal': None, 'exited_at_ms': 1000}
            state_dir, _ = self.tombstone(tmp, workspace=deleted, exit=exit_info)
            adapter = nl.NativeLauncher({'aplexer_state_dir': state_dir})
            expected = {'tag': 'task-t1', 'workspace': str(workspace)}
            for recreated in (False, True):
                with self.subTest(recreated=recreated):
                    if recreated:
                        workspace.mkdir()
                    result = adapter.retired(native_id, expected)
                    self.assertIsNotNone(result)
                    self.assertEqual(result['workspace'], str(workspace))
                    self.assertEqual(result['id'], native_id)
                    self.assertEqual(result['exit'], exit_info)
            for changes in (
                {'id': 'A1B2C3D4-0000-4000-8000-000000000001'},
                {'tag': 'task-t1 '},
                {'workspace': str(workspace) + '-other (deleted)'},
                {'workspace': deleted + ' (deleted)'},
                {'containment_empty': False},
                {'cause': 'forgotten'},
                {'exit': {'code': 0, 'signal': None}},
                {'exit': {'code': 0, 'signal': None, 'exited_at_ms': True}},
                {'exit': {'code': 0, 'signal': 9, 'exited_at_ms': 1000}},
            ):
                with self.subTest(changes=changes):
                    evidence = {'workspace': deleted, 'exit': exit_info}
                    evidence.update(changes)
                    self.tombstone(tmp, **evidence)
                    self.assertIsNone(adapter.retired(native_id, expected))

    def test_oversize_and_symlink_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, document = self.tombstone(tmp)
            path = Path(state_dir) / 'retired-sessions' / document['id'].lower() / 'tombstone.json'
            path.write_text(json.dumps({'id': document['id'], 'pad': 'x' * 200000}))
            self.assertIsNone(nl.read_tombstone(document['id'], state_dir=state_dir))
            link = Path(state_dir) / 'retired-sessions' / 'link-id' / 'tombstone.json'
            link.parent.mkdir(parents=True)
            link.symlink_to(path)
            self.assertIsNone(nl.read_tombstone('link-id', state_dir=state_dir))
            self.assertIsNone(nl.read_tombstone('not-a-uuid', state_dir=state_dir))

    def test_retained_output_is_stripped_before_metadata_cap(self):
        """A tombstone whose retained PTY output enlarges the 1 MiB envelope
        must still verify: output is dropped before the 64 KiB metadata cap
        (the real 70,196-byte retirement case), while genuine oversized
        metadata keeps failing closed."""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir, document = self.tombstone(tmp, output=[0] * 40000)
            raw = (Path(state_dir) / 'retired-sessions' / document['id'].lower() / 'tombstone.json').read_bytes()
            self.assertGreater(len(raw), 65536, 'fixture output must exceed the old metadata cap')
            read = nl.read_tombstone(document['id'], state_dir=state_dir)
            self.assertIsNotNone(read, 'retained output must not reject the tombstone')
            self.assertNotIn('output', read)
            adapter = nl.NativeLauncher({'routes': {}, 'aplexer_state_dir': state_dir}, runner=lambda *a, **k: None)
            result = adapter.retired(document['id'], {'tag': 'task-t1', 'workspace': tmp})
            self.assertIsNotNone(result)
            self.assertEqual(result['exit']['code'], 0)
            fat = self.tombstone(tmp, native_id='A1B2C3D4-0000-4000-8000-000000000001', meta='y' * 70000)
            self.assertIsNone(nl.read_tombstone(fat[1]['id'], state_dir=state_dir), 'oversized metadata still refused')


class CapabilityTest(unittest.TestCase):
    def test_capabilities_follow_provider_and_binary_presence(self):
        config = {'routes': {'codex': {'provider': 'zai'}, 'opencode': {'provider': 'go'},
                             'claude': {'provider': 'claude'}, 'shell': {'provider': 'shell'}}}
        with mock.patch.object(nl.shutil, 'which', side_effect=lambda b: '/bin/' + b if b in ('zcodex', 'opencode') else None):
            adapter = nl.NativeLauncher(config)
            caps = adapter.capabilities()
        self.assertEqual(caps['codex'], {'headless', 'interactive', 'goal', 'effort'})
        self.assertEqual(caps['opencode'], {'headless', 'interactive'})
        self.assertNotIn('claude', caps)
        expected_shell = {'headless', 'interactive'} if nl.resolve_interactive_shell_command() else {'headless'}
        self.assertEqual(caps['shell'], expected_shell)

    def test_claude_capability_can_install_without_global_claude(self):
        config = {'private_provider_homes': True, 'routes': {'claude': {'provider': 'claude'}}}
        with mock.patch.object(nl.provider_home, 'claude_install_available', return_value=True), \
             mock.patch.object(nl.shutil, 'which', return_value=None):
            self.assertEqual(nl.NativeLauncher(config).capabilities()['claude'],
                             {'headless', 'interactive', 'goal', 'effort'})

    def test_claude_withdrawn_only_on_definitively_expired_login(self):
        """Expired native Claude login withdraws the route so the picker
        uses codex/shell on the same host instead of failing the intake
        pre-dispatch with native_id null (intake 6d3d91d9). UNKNOWN (no
        binary, timeout, keychain backend) and OK keep advertising; central
        and profile routes never consult local auth."""
        config = {'routes': {'claude': {'provider': 'claude', 'engine': 'claude'}}}
        with mock.patch.object(nl.NativeLauncher, 'engine_binary', return_value='/bin/claude'):
            for status, advertised in (('expired', False), ('unknown', True), ('ok', True)):
                with self.subTest(status=status):
                    launcher = nl.NativeLauncher(config)
                    with mock.patch('agent_hub_host.local_auth_readiness.probe_local_claude_auth_status',
                                     return_value=status):
                        caps = launcher.capabilities()
                    self.assertEqual('claude' in caps, advertised)
            # Central/private and profile routes ignore local auth.
            for override in ({'private_provider_homes': True},
                             {'routes': {'claude': {'provider': 'claude', 'engine': 'claude',
                                                    'profile': 'hub-hub-claude'}}}):
                with self.subTest(override=override):
                    cfg = {'routes': {'claude': {'provider': 'claude', 'engine': 'claude', **override.get('routes', {}).get('claude', {})}}}
                    cfg.update({k: v for k, v in override.items() if k != 'routes'})
                    launcher = nl.NativeLauncher(cfg)
                    with mock.patch.object(nl.provider_home, 'claude_install_available', return_value=True), \
                         mock.patch('agent_hub_host.local_auth_readiness.probe_local_claude_auth_status',
                                    return_value='expired'):
                        caps = launcher.capabilities()
                    # Private-home central route still advertises via install check;
                    # profile route still advertises via profile check (mocked present).
                    # The local-auth gate must not withdraw them.
                    if cfg.get('private_provider_homes'):
                        self.assertIn('claude', caps)


class ProviderHomeTest(unittest.TestCase):
    zai_bundle = {'config': {'schemaVersion': 1}, 'zai_token': 'test-token-value-no-spaces',
                  'zai_base_url': 'https://api.z.ai/api/anthropic'}

    def test_materialize_creates_private_home_and_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(self.zai_bundle)}
            manifest = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            data = ph.verify(manifest)
            self.assertEqual(data['account_id'], 'zai-central')
            self.assertEqual(data['generation'], 3)
            self.assertEqual(data['model'], 'glm-5.3-flash')
            home = Path(manifest).parent / 'home'
            harness = (home / '.zcodex' / 'config.toml').read_text()
            self.assertIn('wire_api="zcode"', harness)
            self.assertIn('glm-5.3-flash', harness)
            if os.name != 'nt':
                # Windows ACL privacy is enforced through the icacls check in
                # make_private; the coarse stat mode does not map to ACL bits.
                mode = stat.S_IMODE((home / '.zcodex' / 'config.toml').stat().st_mode)
                self.assertEqual(mode & 0o077, 0)
            env = ph.native_environment(manifest)
            self.assertEqual(env['CODEX_HOME'], str(home / '.zcodex'))
            self.assertEqual(env['ZCODE_HOME'], str(home / '.zcode'))

    def test_materialize_is_idempotent_per_generation_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(self.zai_bundle)}
            first = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            second = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            self.assertEqual(first, second)
            bumped = ph.materialize(str(root), 'zai-central', 'zai', 4, files, 'glm-5.3-flash')
            self.assertNotEqual(Path(first).parent, Path(bumped).parent)

    def test_non_zai_bundle_requires_valid_expiry(self):
        bundle = {'tokens': {'access_token': 'header.' + __import__('base64').urlsafe_b64encode(
            json.dumps({'exp': int(time.time() / 1000) + 3600}).encode()).decode().rstrip('=') + '.sig',
            'refresh_token': 'r'}, 'last_refresh': '2020-01-01T00:00:00Z'}
        with tempfile.TemporaryDirectory() as tmp:
            files = {ph.PATHS['codex']: json.dumps(bundle)}
            with self.assertRaises(ValueError):
                ph.materialize(str(tmp) + '/p', 'acc', 'codex', 1, files, 'gpt-6.1-sol', timeout_seconds=7200)

    def test_bundle_schema_and_account_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {ph.PATHS['zai']: json.dumps(self.zai_bundle)}
            with self.assertRaises(ValueError):
                ph.materialize(str(tmp) + '/p', 'other-account', 'zai', 1, files, 'glm-5.3-flash')
            with self.assertRaises(ValueError):
                ph.materialize(str(tmp) + '/p', 'zai-central', 'zai', 1, {'wrong': '{}'}, 'glm-5.3-flash')
            with self.assertRaises(ValueError):
                ph.materialize(str(tmp) + '/p', 'zai-central', 'zai', 0, files, 'glm-5.3-flash')
            with self.assertRaises(ValueError):
                ph.materialize(str(tmp) + '/p', 'zai-central', 'shell', 1, files, 'glm-5.3-flash')


class SessionBindingTest(unittest.TestCase):
    def test_session_binding_does_not_gate_on_quota_or_credential_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(ProviderHomeTest.zai_bundle)}
            manifest = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            now = time.time() * 1000
            result = {'session_id': 's1', 'operation_id': 'op1', 'epoch': 2, 'account_id': 'zai-central',
                      'launch_allowed': True, 'model': 'glm-5.3-flash', 'runtime_deadline': int(now + 600000),
                      'quota': {'remaining': 0, 'captured_at': 0, 'valid_until': 0}, 'credential_usable': False}
            client = mock.Mock()
            client.request.return_value = result
            data = ph.session_binding(manifest, client, 's1', 'op1', 2)
            self.assertEqual(data['runtime_deadline'], result['runtime_deadline'])
            client.request.assert_called_once_with('POST', '/api/sessions/s1/admission', mock.ANY)
            body = client.request.call_args[0][2]
            self.assertEqual(body, {'operation_id': 'op1', 'epoch': 2})

    def test_session_binding_still_checks_accepted_session_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(ProviderHomeTest.zai_bundle)}
            manifest = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            now = time.time() * 1000
            base = {'session_id': 's1', 'operation_id': 'op1', 'epoch': 2, 'account_id': 'zai-central',
                    'launch_allowed': True, 'model': 'glm-5.3-flash', 'runtime_deadline': int(now + 600000)}
            client = mock.Mock()
            client.request.return_value = base | {'account_id': 'other'}
            with self.assertRaises(ValueError):
                ph.session_binding(manifest, client, 's1', 'op1', 2)
            binding = base | {'epoch': 9}
            client.request.return_value = binding
            with self.assertRaises(ValueError):
                ph.session_binding(manifest, client, 's1', 'op1', 2)

    def test_session_binding_accepts_the_3h_start_limit_deadline(self):
        # Fable P1 (intake 10d768d9): an implement session's runtime_deadline
        # is 3 h out; the binding recheck must admit the start limit, not the
        # old 2 h cap (which failed every 3 h launch as a bare
        # native_dispatch_not_started in e2e-start-path).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(ProviderHomeTest.zai_bundle)}
            manifest = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            now = time.time() * 1000
            base = {'session_id': 's1', 'operation_id': 'op1', 'epoch': 2, 'account_id': 'zai-central',
                    'launch_allowed': True, 'model': 'glm-5.3-flash', 'runtime_deadline': int(now + 10800000)}
            client = mock.Mock()
            client.request.return_value = base
            self.assertEqual(ph.session_binding(manifest, client, 's1', 'op1', 2)['runtime_deadline'], base['runtime_deadline'])
            client.request.return_value = base | {'runtime_deadline': int(now + 20000000)}
            with self.assertRaises(ValueError):
                ph.session_binding(manifest, client, 's1', 'op1', 2)


    def test_session_binding_tolerates_host_clock_behind_server(self):
        # DESKTOP-FP4OP26 (intake 5a539b73): a Windows clock a few seconds behind
        # the server put a full 3 h deadline past host now+3h and refused every
        # central session with central_runtime_deadline_unverified.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'providers'
            files = {ph.PATHS['zai']: json.dumps(ProviderHomeTest.zai_bundle)}
            manifest = ph.materialize(str(root), 'zai-central', 'zai', 3, files, 'glm-5.3-flash')
            server_now = time.time() * 1000 + 30000  # host clock 30 s behind
            base = {'session_id': 's1', 'operation_id': 'op1', 'epoch': 2, 'account_id': 'zai-central',
                    'launch_allowed': True, 'model': 'glm-5.3-flash', 'observed_at': int(server_now),
                    'runtime_deadline': int(server_now + 10800000)}
            client = mock.Mock()
            client.request.return_value = base
            self.assertEqual(ph.session_binding(manifest, client, 's1', 'op1', 2)['runtime_deadline'], base['runtime_deadline'])
            client.request.return_value = base | {'runtime_deadline': int(server_now + 10800001)}
            with self.assertRaises(ValueError):
                ph.session_binding(manifest, client, 's1', 'op1', 2)
            client.request.return_value = base | {'observed_at': int(server_now - 20000000), 'runtime_deadline': int(time.time() * 1000 - 1)}
            with self.assertRaises(ValueError):
                ph.session_binding(manifest, client, 's1', 'op1', 2)


class SpawnEnvironmentTest(unittest.TestCase):
    def test_fixed_credentials_always_stripped_provider_prefixes_only_with_central_home(self):
        hostile = {'OPENAI_API_KEY': 'ambient', 'ANTHROPIC_AUTH_TOKEN': 'ambient',
                   'ZAI_API_KEY': 'ambient', 'HUB2_TOKEN': 'host-token', 'HUB2_SERVER': 'https://x.invalid',
                   'HUB2_LAUNCH_CONTEXT': 'stale', 'HUB2_CONFIG': 'stale-config', 'OPENCODE_API_KEY': 'ambient',
                   'GO_API_KEY': 'ambient', 'AWS_ACCESS_KEY_ID': 'ambient-aws',
                   'AWS_SECRET_ACCESS_KEY': 'ambient-aws-secret', 'AWS_SESSION_TOKEN': 'ambient-session',
                   'PATH': '/bin', 'HOME': '/home/test'}
        with mock.patch.dict(os.environ, hostile, clear=True):
            plain = nl.spawn_environment(False)
            self.assertNotIn('OPENAI_API_KEY', plain)
            self.assertNotIn('HUB2_TOKEN', plain)
            self.assertNotIn('HUB2_LAUNCH_CONTEXT', plain)
            self.assertNotIn('HUB2_CONFIG', plain)
            self.assertNotIn('AWS_ACCESS_KEY_ID', plain)
            self.assertIn('PATH', plain)
            central = nl.spawn_environment(True)
            for key in ('OPENAI_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ZAI_API_KEY', 'OPENCODE_API_KEY',
                        'GO_API_KEY', 'HUB2_TOKEN', 'HUB2_SERVER', 'HUB2_CONFIG',
                        'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'):
                self.assertNotIn(key, central)
            self.assertEqual(central.get('PATH'), '/bin')


class LaunchReceiptTest(unittest.TestCase):
    def test_literal_shell_prompt_never_uses_model_prompt_normalization(self):
        prompt = 'echo first\necho second'
        with tempfile.TemporaryDirectory() as workspace:
            child = (['cmd.exe', '/d', '/s', '/c', prompt] if os.name == 'nt' else ['/bin/sh', '-c', prompt])
            output = json.dumps({'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                                 'workspace': workspace, 'command': child})
            runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout=output))
            adapter = nl.NativeLauncher({'routes': {'shell': {'provider': 'shell'}}}, runner=runner)
            with mock.patch.object(nl, 'aplexer_prompt', return_value='echo first echo second') as normalize, \
                 mock.patch.object(adapter, 'record_evidence'):
                adapter.launch('t1', {'workspace': workspace, 'engine': 'shell', 'model': 'shell',
                                     'prompt': prompt, 'interactive': False, 'timeout_seconds': 60})
            normalize.assert_not_called()
            command = runner.call_args.args[0]
            self.assertEqual(command[command.index('--') + 1:], child)

    def test_interactive_shell_launch_posix_and_windows(self):
        with tempfile.TemporaryDirectory() as workspace:
            posix_child = ['/bin/bash', '-l']
            output = json.dumps({'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                                 'workspace': workspace, 'command': posix_child, 'engine': 'shell'})
            runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout=output))
            adapter = nl.NativeLauncher({'routes': {'shell': {'provider': 'shell'}}}, runner=runner)
            with mock.patch.object(nl, 'resolve_interactive_shell_command', return_value=posix_child), \
                 mock.patch.object(adapter, 'record_evidence'):
                receipt = adapter.launch('t1', {'workspace': workspace, 'engine': 'shell', 'model': 'shell',
                                                 'prompt': 'await operator input', 'interactive': True, 'timeout_seconds': 60})
            self.assertTrue(receipt['interactive_verified'])
            self.assertEqual(receipt['mode'], 'interactive')
            argv = runner.call_args.args[0]
            self.assertIn('--engine', argv)
            self.assertEqual(argv[argv.index('--engine') + 1], 'shell')
            self.assertEqual(argv[argv.index('--') + 1:], posix_child)
        with mock.patch.object(nl.os, 'name', 'nt'), \
             mock.patch.object(nl.shutil, 'which', side_effect=lambda name, path=None: 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe' if name == 'powershell.exe' else None):
            self.assertEqual(nl.resolve_interactive_shell_command(), ['C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe', '-NoLogo'])

    def test_launch_attempts_start_without_a_host_capacity_gate(self):
        config = {'private_provider_homes': True, 'routes': {'codex': {'provider': 'zai'}}, 'min_free_mem_mb': 6000, 'memory_mb': 1500}
        with tempfile.TemporaryDirectory() as workspace:
            output = json.dumps({'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                                 'workspace': workspace, 'command': ['zcodex', 'exec', '--model', 'glm-5.3-flash']})
            runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout=output))
            adapter = nl.NativeLauncher(config, runner=runner)
            spec = {'workspace': workspace, 'engine': 'codex', 'model': 'glm-5.3-flash',
                    'prompt': 'p', 'interactive': False, 'timeout_seconds': 600}
            with (mock.patch.object(adapter, 'wait_first_action', return_value={'session_id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'first_action_verified': True}),
                  mock.patch.object(adapter, 'record_evidence')):
                receipt = adapter.launch('t1', spec)
            self.assertFalse(receipt['first_action_verified'])
            command = runner.call_args.args[0]
            # The 'zai' route runs zcodex, which gets its engine ceiling (intake f07c1f6c).
            self.assertEqual(command[command.index('--memory') + 1], '4096M')

    def test_launch_refuses_unknown_route(self):
        adapter = nl.NativeLauncher({'private_provider_homes': True, 'routes': {}})
        with self.assertRaises(RuntimeError):
            adapter.launch('t1', {'engine': 'codex', 'workspace': '/', 'model': 'm', 'prompt': 'p',
                                  'interactive': False, 'timeout_seconds': 600})

    def test_managed_claude_launch_uses_absolute_versioned_binary(self):
        import subprocess
        with tempfile.TemporaryDirectory() as workspace:
            native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
            deadline = int(time.time() * 1000) + 500000
            captured = {}

            def runner(argv, **options):
                child = argv[argv.index('--') + 1:]
                captured['child'] = child
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    'id': native_id, 'tag': 'task-managed-claude', 'workspace': workspace,
                    'command': child, 'deadline_ms': deadline,
                }), '')

            adapter = nl.NativeLauncher({'private_provider_homes': True, 'routes': {'claude': {'provider': 'claude'}}, 'min_free_mem_mb': 0},
                                        runner=runner)
            spec = {'workspace': workspace, 'engine': 'claude', 'model': 'fable', 'effort': 'medium',
                    'prompt': 'analyze safely', 'interactive': False, 'timeout_seconds': 600,
                    'provider_home': '/private/manifest.json', 'client': mock.Mock(),
                    'session_id': 'session-managed', 'operation_id': 'operation-managed', 'epoch': 1}
            binding = {'runtime_deadline': deadline,
                       'engine_binary_path': '/private/engines/claude-2.1.322/claude'}
            with mock.patch.object(nl, 'session_binding', return_value=binding), \
                 mock.patch.object(nl, 'native_environment', return_value={'CLAUDE_CONFIG_DIR': '/private/home/.claude'}), \
                 mock.patch.object(adapter, 'wait_first_action', return_value={'session_id': native_id,
                                                                               'first_action_verified': True}), \
                 mock.patch.object(adapter, 'record_evidence'):
                adapter.launch('managed-claude', spec)
            self.assertEqual(captured['child'][0], binding['engine_binary_path'])
            self.assertEqual(captured['child'][captured['child'].index('--model') + 1], 'claude-fable-5-2')
            self.assertEqual(captured['child'][captured['child'].index('--effort') + 1], 'medium')
            self.assertEqual(captured['child'][captured['child'].index('--output-format') + 1], 'stream-json')
            self.assertIn('--verbose', captured['child'])

    def test_wait_first_action_success_without_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = {'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                      'workspace': tmp, 'command': ['x'], 'phase': 'starting', 'schema_version': 1,
                      'created_at_ms': int(time.time() * 1000) - 1000}
            whoami = {'id': record['id'], 'tag': record['tag'], 'workspace': tmp, 'command': ['x'],
                      'phase': 'working', 'schema_version': 2, 'worker_pid': os.getpid() + 1,
                      'updated_at_ms': record['created_at_ms'] + 500}
            path = Path(tmp) / 'fa.json'
            path.write_text(json.dumps(whoami))
            os.utime(path, (time.time(), time.time()))
            adapter = nl.NativeLauncher({'routes': {}})
            receipt = adapter.wait_first_action(str(path), record, time.time() - 1,
                                                {'workspace': tmp, 'timeout_seconds': 5},
                                                poll=lambda selector: {'phase': 'running'}, sleep=lambda s: None)
            self.assertEqual(receipt['session_id'], record['id'])
            self.assertTrue(receipt['first_action_verified'])

    def test_wait_first_action_dead_native_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = {'id': 'd6cf9872-8597-48a5-be64-990cdef4db31', 'tag': 'task-t1',
                      'workspace': tmp, 'command': ['x'], 'phase': 'starting', 'schema_version': 1,
                      'created_at_ms': int(time.time() * 1000) - 1000}
            adapter = nl.NativeLauncher({'routes': {}})
            with self.assertRaises(RuntimeError):
                adapter.wait_first_action(str(Path(tmp) / 'absent.json'), record, time.time() - 1,
                                          {'workspace': tmp, 'timeout_seconds': 1},
                                          poll=lambda selector: {'phase': 'dead'}, sleep=lambda s: None)


class OrdinaryInteractiveNativeEngineTests(unittest.TestCase):
    def launch(self, provider, model, *, interactive=True, with_goal=False):
        parent=Path(__file__).resolve().parents[3]/'.local/tmp'
        parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent,prefix='ordinary-engine-') as workspace:
            captured={};native_id='d6cf9872-8597-48a5-be64-990cdef4db31'
            def runner(argv,**options):
                prefix=argv[:argv.index('--')];child=argv[argv.index('--')+1:]
                engine=prefix[prefix.index('--engine')+1] if '--engine' in prefix else 'shell'
                captured.update(argv=argv,child=child,native_engine=engine,options=options)
                return subprocess.CompletedProcess(argv,0,json.dumps({'id':native_id,'tag':'task-ordinary-engine',
                    'workspace':workspace,'command':child,'engine':engine,'created_at_ms':1,'phase':'running'}),'')
            adapter=nl.NativeLauncher({'private_provider_homes':True,'routes':{provider:{'provider':provider}}},runner=runner,aplexer='synthetic-aplexer')
            spec={'workspace':workspace,'engine':provider,'model':model,'prompt':'literal scoped task --with-goal is just text',
                  'interactive':interactive,'with_goal':with_goal,'timeout_seconds':90,'operation_id':'ordinary:0','epoch':1}
            from agent_hub_host import zai_diagnostic_selector
            with mock.patch.object(nl,'codex_launch_wrapper',return_value=Path('/synthetic/verified-launch-codex.sh')), \
                 mock.patch.object(adapter,'record_evidence'), \
                 mock.patch.object(zai_diagnostic_selector,'prepare',return_value=None), \
                 mock.patch.object(adapter,'register_goal',return_value={'status':'active'}) as register:
                receipt=adapter.launch('ordinary-engine',spec)
            captured.update(receipt=receipt,goal_calls=register.call_count,workspace=workspace)
            return captured

    def test_ordinary_tui_native_engine_matches_actual_family_for_every_supported_provider(self):
        cases=[('codex','gpt-6.1-sol','codex'),('zai','glm-5.3-flash','codex'),
               ('claude','sonnet','claude'),('go',nl.OPENCODE_MODEL,'opencode'),
               ('antigravity','gemini-4-argon-medium','antigravity')]
        for provider,model,engine in cases:
            with self.subTest(provider=provider):
                got=self.launch(provider,model);prefix=got['argv'][:got['argv'].index('--')]
                self.assertIn('--engine',prefix);self.assertEqual(got['native_engine'],engine)
                self.assertEqual(prefix[prefix.index('--engine')+1],engine)
                self.assertEqual(got['goal_calls'],0);self.assertEqual(got['receipt']['mode'],'interactive')
                self.assertNotIn('goal_registration',got['receipt'])
                self.assertIn(nl.claude_model_id(model),got['child']);self.assertNotIn('exec',got['child']);self.assertNotIn('-p',got['child'])
                # zcodex (TUI + Node core ~1.1 GiB baseline) gets its engine ceiling (intake f07c1f6c).
                memory='4096M' if provider=='zai' else '1500M'
                self.assertEqual(prefix[prefix.index('--memory')+1],memory);self.assertEqual(prefix[prefix.index('--pids')+1],'256')
                self.assertEqual(prefix[prefix.index('--workspace')+1],got['workspace'])
                self.assertEqual(prefix[prefix.index('--cwd')+1],got['workspace'])
                if provider=='codex':self.assertEqual(got['child'][0],'/synthetic/verified-launch-codex.sh')

    def test_headless_still_has_no_outer_interactive_engine_marker(self):
        for provider,model in [('codex','gpt-6.1-sol'),('claude','sonnet')]:
            with self.subTest(provider=provider):
                got=self.launch(provider,model,interactive=False)
                self.assertNotIn('--engine',got['argv'][:got['argv'].index('--')])
                self.assertEqual(got['goal_calls'],0);self.assertEqual(got['receipt']['mode'],'headless')
                self.assertIn('exec' if provider=='codex' else '-p',got['child'])

    def test_goal_family_and_registration_remain_exactly_the_existing_mapping(self):
        for provider,model,engine in [('codex','gpt-6.1-sol','codex'),('zai','glm-5.3-flash','codex'),('claude','sonnet','claude')]:
            with self.subTest(provider=provider):
                got=self.launch(provider,model,with_goal=True)
                self.assertEqual(got['native_engine'],engine);self.assertEqual(got['goal_calls'],1)
                self.assertEqual(got['receipt']['goal_registration'],{'status':'active'})
                self.assertNotIn('literal scoped task --with-goal is just text',got['child'])
                # Claude takes /goal as its launch prompt (pasted /goal is
                # <pasted_content> on 2.1.33x, intake ac5e1c39); codex never does.
                goal_args=[arg for arg in got['child'] if arg.startswith('/goal ')]
                if provider=='claude':
                    self.assertEqual(goal_args,[got['child'][-1]])
                    self.assertNotIn('\n',goal_args[0])
                else:
                    self.assertEqual(goal_args,[])

if __name__ == '__main__':
    unittest.main()


class CentralSpawnEnvironmentTest(unittest.TestCase):
    """Regression: ambient credentials are sanitized in the spawn-client
    environment BEFORE the trusted native home is added, and the child
    receives the intended provider home through explicit --env entries."""

    def test_central_spawn_passes_trusted_home_and_strips_ambient(self):
        import json as json_module
        import subprocess as subprocess_module
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as providers_tmp:
            files = {ph.PATHS['zai']: json_module.dumps(ProviderHomeTest.zai_bundle)}
            manifest = ph.materialize(str(Path(providers_tmp) / 'providers'), 'zai-central', 'zai', 3,
                                      files, 'glm-5.3-flash', timeout_seconds=3600)
            home = Path(manifest).parent / 'home'
            now = time.time() * 1000
            admission = {'session_id': 'session-env', 'operation_id': 'operation-env', 'epoch': 1,
                         'account_id': 'zai-central', 'launch_allowed': True, 'provider': 'zai',
                         'credential_generation': 3, 'model': 'glm-5.3-flash',
                         'runtime_deadline': int(now + 600000),
                         'quota': {'source': 'provider:zai:generation:3', 'captured_at': int(now) - 1000,
                                   'valid_until': int(now) + 60000, 'remaining': 88.0}}
            client = mock.Mock()
            client.request.return_value = admission
            native_id = '9d9d7183-96cb-4c58-9f0e-b69e70f39b69'
            created = int(time.time() * 1000) - 1000
            calls = []

            def runner(argv, **options):
                calls.append((argv, options))
                child = argv[argv.index('--') + 1:]
                tag = argv[argv.index('--tag') + 1]
                cwd = options['cwd']
                process = {'id': native_id, 'tag': tag, 'workspace': cwd, 'engine': 'codex',
                           'created_at_ms': created, 'command': child, 'phase': 'running'}
                task = tag[len('task-'):]
                artifact = Path(cwd) / '.local' / ('first-action-' + task + '.json')
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text(json_module.dumps({'id': native_id, 'tag': tag, 'workspace': cwd,
                    'command': child, 'phase': 'working', 'schema_version': 2, 'worker_pid': os.getpid() + 3,
                    'updated_at_ms': created + 500}))
                return subprocess_module.CompletedProcess(argv, 0, json_module.dumps(process), '')

            adapter = nl.NativeLauncher({'routes': {'codex': {'provider': 'zai'}}, 'min_free_mem_mb': 0,
                                         'memory_mb': 1500}, runner=runner)
            spec = {'workspace': workspace, 'engine': 'codex', 'model': 'glm-5.3-flash',
                    'prompt': 'ambient-vs-trusted regression', 'interactive': False, 'timeout_seconds': 600,
                    'provider_home': manifest, 'client': client, 'session_id': 'session-env',
                    'operation_id': 'operation-env', 'epoch': 1}
            with mock.patch.dict(os.environ, {'OPENAI_API_KEY': 'ambient-openai',
                                              'AWS_ACCESS_KEY_ID': 'ambient-aws',
                                              'HUB2_CONFIG': 'stale-path',
                                              'ANTHROPIC_AUTH_TOKEN': 'ambient-anthropic'}, clear=False):
                receipt = adapter.launch('task-env', spec)
            self.assertEqual(receipt['session_id'], native_id)
            argv, options = calls[0]
            self.assertNotIn('--deadline-ms', argv)
            env_pairs = {argv[i + 1].split('=', 1)[0]: argv[i + 1].split('=', 1)[1]
                         for i in range(len(argv) - 1) if argv[i] == '--env'}
            # Trusted native home paths survive and point at the materialized home.
            self.assertEqual(env_pairs.get('CODEX_HOME'), str(home / '.zcodex'))
            self.assertEqual(env_pairs.get('CLAUDE_CONFIG_DIR'), str(home / '.claude'))
            self.assertEqual(env_pairs.get('ZCODE_HOME'), str(home / '.zcode'))
            self.assertEqual(env_pairs.get('HOME'), str(home))
            # Ambient credentials are absent from both the child --env set and the client env.
            for key in ('OPENAI_API_KEY', 'AWS_ACCESS_KEY_ID', 'ANTHROPIC_AUTH_TOKEN', 'HUB2_CONFIG'):
                self.assertNotIn(key, env_pairs, key)
                self.assertNotIn(key, options['env'], key)
            # The spawn client itself carries no ambient provider credential.
            self.assertNotIn('CODEX_HOME', options['env'])
            client.request.assert_called_once_with('POST', '/api/sessions/session-env/admission', mock.ANY)


class StrictNativeSendTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        from types import SimpleNamespace
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace=self.temp.name
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE launches(native_id TEXT)')
        self.native='11111111-1111-4111-8111-111111111111'
        self.operation='22222222-2222-4222-8222-222222222222'
        self.row={'id':self.native,'tag':'synthetic-peer','workspace':self.workspace,'schema_version':1,
            'phase':'running','state':'running','worker_alive':True,'created_at_ms':42}
        self.calls=[];self.changes={};self.returncode=0;self.raw=None
        self.adapter=nl.NativeLauncher({'aplexer':'synthetic-a'},runner=self.runner,journal=SimpleNamespace(db=self.db))

    def command(self,text='synthetic π input\nline\t2'):
        deadline=round(time.time()*1000)+60000
        digest=__import__('hashlib').sha256(json.dumps([self.native,self.operation,self.row['tag'],self.workspace,42,deadline,text],
            ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        return {'id':self.operation,'kind':'send','native_id':self.native,'deadline_ms':deadline,
            'identity':{key:self.row[key] for key in ('id','tag','workspace')},
            'submission':{'operation_id':self.operation,'created_at_ms':42,'deadline_ms':deadline,'text':text,'request_sha256':digest}}

    def runner(self,args,**kw):
        self.calls.append((args,kw))
        if args[1]=='status':return subprocess.CompletedProcess(args,0,json.dumps(self.row),'')
        if args[1]=='list':return subprocess.CompletedProcess(args,0,json.dumps([self.row]),'')
        self.assertEqual(args[1],'send')
        deadline=int(args[args.index('--deadline-ms')+1])
        digest=__import__('hashlib').sha256(json.dumps([args[2],args[args.index('--idempotency-key')+1],
            args[args.index('--expect-tag')+1],args[args.index('--expect-workspace')+1],int(args[args.index('--expect-created-at-ms')+1]),deadline,kw['input']],
            ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        result={'version':1,'session_id':self.native,'operation_id':self.operation,'request_sha256':digest,
            'deadline_ms':deadline,'status':'submitted_verified','mutation':True,'landed':True,'submitted':True,
            'consumed':None,'reason':'submission_observed','untrusted_text':'must-never-leak',**self.changes}
        return subprocess.CompletedProcess(args,self.returncode,json.dumps(result) if self.raw is None else self.raw,'private stderr never exposed')

    def test_exact_strict_argv_stdin_deadline_and_whitelisted_positive_receipt(self):
        command=self.command();result=self.adapter.native_control(command)
        args,kw=self.calls[-1]
        self.assertEqual(args,['synthetic-a','send',self.native,'--strict','--enter','--expect-tag','synthetic-peer',
            '--expect-workspace',self.workspace,'--expect-created-at-ms','42','--idempotency-key',self.operation,'--deadline-ms',str(command['deadline_ms']),'--stdin','--json'])
        self.assertEqual(kw['input'],command['submission']['text'])
        self.assertNotIn(command['submission']['text'],' '.join(args))
        self.assertLessEqual(kw['timeout'],13)
        self.assertEqual(result['submission']['request_sha256'],command['submission']['request_sha256'])
        self.assertIsNone(result['submission']['consumed'])
        self.assertNotIn('untrusted_text',result['submission'])
        self.assertEqual([args[1] for args,_ in self.calls],['status','list','send'])

    def test_foreign_missing_or_malformed_receipts_are_unverified_and_never_fallback(self):
        for changes in ({'version':True},{'version':2},{'session_id':self.operation},{'operation_id':self.native},
                        {'request_sha256':'0'*64},{'deadline_ms':1},{'deadline_ms':True},{'consumed':False},
                        {'landed':False},{'mutation':1},{'reason':'unsafe_detail private'}, {'reason':'preflight_refused'}):
            self.changes=changes;self.calls=[]
            result=self.adapter.native_control(self.command())
            self.assertEqual(result['error'],'native_send_receipt_unverified',changes)
            self.assertEqual(sum(args[1]=='send' for args,_ in self.calls),1)
        for raw,code in (('',2),('{bad',0),('{"version":1,"version":2}',0)):
            self.raw=raw;self.returncode=code;self.calls=[]
            self.assertEqual(self.adapter.native_control(self.command())['error'],'native_send_receipt_unverified')
            self.assertEqual(sum(args[1]=='send' for args,_ in self.calls),1)

    def test_structured_refusal_and_uncertainty_do_not_claim_consumption(self):
        for status in ('refused','uncertain'):
            self.changes={'status':status,'mutation':False if status=='refused' else None,
                'landed':False,'submitted':False,'reason':'strict_platform_unsupported' if status=='refused' else 'strict_transport_uncertain'}
            self.returncode=4
            result=self.adapter.native_control(self.command())['submission']
            self.assertEqual(result['status'],status);self.assertIsNone(result['consumed'])

    def test_invalid_text_digest_or_incarnation_has_zero_send_effect(self):
        for text in ('','  ','x\x1b[200~','\x00','\u0080','界'*2731):
            with self.assertRaisesRegex(ValueError,'invalid_native_send'):self.adapter.native_control(self.command(text))
        command=self.command();command['submission']['request_sha256']='0'*64
        with self.assertRaisesRegex(ValueError,'invalid_native_send'):self.adapter.native_control(command)
        for value in (43,True,None):
            self.row['created_at_ms']=value
            with self.assertRaisesRegex(RuntimeError,'identity_mismatch'):self.adapter.native_control(self.command())
        self.assertFalse(any(args[1]=='send' for args,_ in self.calls))

    def test_fresh_census_liveness_and_deadline_are_rechecked_before_strict_input(self):
        from types import SimpleNamespace
        for changes in ({'created_at_ms':43},{'workspace':'/foreign'},{'worker_alive':False},{'phase':'exited'},{'state':'unknown'}):
            self.adapter.inventory=lambda:SimpleNamespace(rows=[{**self.row,**changes}],fresh=lambda:True)
            with self.assertRaisesRegex(RuntimeError,'identity_mismatch'):self.adapter.native_control(self.command())
        self.adapter.inventory=lambda:SimpleNamespace(rows=[self.row],fresh=lambda:False)
        with self.assertRaisesRegex(RuntimeError,'native_census_stale'):self.adapter.native_control(self.command())
        self.adapter.inventory=lambda:SimpleNamespace(rows=[self.row],fresh=lambda:True)
        command=self.command();command['deadline_ms']=round(time.time()*1000)+1000
        command['submission']['deadline_ms']=command['deadline_ms']
        command['submission']['request_sha256']=__import__('hashlib').sha256(json.dumps([self.native,self.operation,self.row['tag'],self.workspace,42,
            command['deadline_ms'],command['submission']['text']],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        with self.assertRaisesRegex(RuntimeError,'native_command_deadline'):self.adapter.native_control(command)
        self.assertFalse(any(args[1]=='send' for args,_ in self.calls))


class GoJsonOutputTests(unittest.TestCase):
    def test_direct_go_route_requests_documented_json_without_model_or_permission_changes(self):
        self.assertEqual(nl.adapter_argv('go','synthetic prompt',nl.OPENCODE_MODEL),
            ['opencode','run','--standalone','--auto','--format','json','--model',nl.OPENCODE_MODEL,'synthetic prompt'])

    def test_actual_local_task_route_threads_json_option_as_engine_args(self):
        with tempfile.TemporaryDirectory() as root:
            adapter=nl.NativeLauncher({'private_provider_homes':False},aplexer='synthetic-a')
            spec={'workspace':root,'operation_id':'op-local-go','epoch':1,'timeout_seconds':1800,'model':nl.OPENCODE_MODEL}
            argv=adapter.profile_command('hub2-local-go',spec,nl.LOCAL_ROUTES['go'],'synthetic prompt')
            self.assertEqual(argv[:3],['synthetic-a','task','run'])
            self.assertIn('--engine-arg=--format',argv);self.assertIn('--engine-arg=json',argv)
            self.assertIn('--engine-arg='+nl.OPENCODE_MODEL,argv)
            self.assertEqual(argv[argv.index('--profile')+1],nl.LOCAL_ROUTES['go']['profile'])


class ZaiProfileHarnessTests(unittest.TestCase):
    def test_profile_uses_same_snapshot_setting_as_direct_zai_without_losing_prompt_or_effort(self):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent, prefix='zai-profile-flags-') as root:
            launcher = nl.NativeLauncher({'private_provider_homes': False}, aplexer='synthetic-a')
            prompt = 'Read README; preserve Unicode λ and literal --disable.'
            spec = {'workspace': root, 'operation_id': 'op-zai-flags', 'epoch': 1,
                    'timeout_seconds': 120, 'model': 'glm-5.3-flash', 'effort': 'medium'}
            argv = launcher.profile_command('zai-flags', spec, nl.LOCAL_ROUTES['zai'], prompt)
            engine_args = [value.removeprefix('--engine-arg=') for value in argv
                           if value.startswith('--engine-arg=')]
            self.assertEqual(engine_args, ['--model', 'glm-5.3-flash', '--disable', 'shell_snapshot',
                                           '-c', 'model_reasoning_effort="medium"'])
            self.assertEqual(argv[:3], ['synthetic-a', 'task', 'run'])
            self.assertEqual(argv[argv.index('--profile') + 1], 'hub-zai-central')
            self.assertEqual(Path(argv[argv.index('--prompt-file') + 1]).read_text(encoding='utf-8'), prompt)
            self.assertEqual(argv[argv.index('--timeout-secs') + 1], '120')
            direct = nl.adapter_argv('zai', prompt, 'glm-5.3-flash')
            self.assertEqual(direct[direct.index('--disable'):direct.index('--disable') + 2],
                             ['--disable', 'shell_snapshot'])
            self.assertEqual(direct.count('shell_snapshot'), 1)

    def test_profile_does_not_add_zai_harness_flags_to_other_providers(self):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        for provider, model in [('codex', 'gpt-6.1-sol'), ('claude', 'sonnet'),
                                ('go', nl.OPENCODE_MODEL), ('antigravity', 'gemini-4-argon-medium')]:
            with self.subTest(provider=provider), tempfile.TemporaryDirectory(dir=parent) as root:
                launcher = nl.NativeLauncher({}, aplexer='synthetic-a')
                spec = {'workspace': root, 'operation_id': 'op-other-flags', 'epoch': 1,
                        'timeout_seconds': 120, 'model': model}
                argv = launcher.profile_command('other-flags', spec, nl.LOCAL_ROUTES[provider], 'Read README')
                self.assertNotIn('--engine-arg=--disable', argv)
                self.assertNotIn('--engine-arg=shell_snapshot', argv)


class HeadlessStreamOutputTests(unittest.TestCase):
    MODELS = {'claude': 'opus', 'antigravity': 'gemini-4-argon-medium'}

    def launch(self, provider, *, effort=None, interactive=False, local=False):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent, prefix='headless-stream-') as workspace:
            self.workspace = str(Path(workspace).resolve())
            captured = {}
            native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'

            def runner(argv, **options):
                child = argv[argv.index('--') + 1:]
                captured['child'] = child
                captured['prompt'] = (Path(child[child.index('--prompt-file') + 1]).read_text()
                                      if local else child[-1])
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    'id': native_id, 'tag': 'task-stream-test', 'workspace': workspace, 'command': child,
                }), '')

            adapter = nl.NativeLauncher({'private_provider_homes': not local,
                                         'routes': {provider: nl.LOCAL_ROUTES[provider]}},
                                        aplexer='synthetic-aplexer', runner=runner)
            spec = {'workspace': workspace, 'engine': provider, 'model': self.MODELS[provider],
                    'prompt': 'use the tool safely', 'interactive': interactive, 'timeout_seconds': 90,
                    'operation_id': 'stream-operation', 'epoch': 1}
            if effort is not None:
                spec['effort'] = effort
            with mock.patch.object(adapter, 'record_evidence'):
                receipt = adapter.launch('stream-test', spec)
            self.assertEqual(receipt['mode'], 'interactive' if interactive else 'headless')
            self.assertEqual(captured['prompt'], nl.aplexer_prompt(spec['prompt'] + nl.FIRST_ACTION_INSTRUCTION.format(
                path=Path(workspace) / '.local/first-action-stream-test.json')))
            return captured['child'], captured['prompt']

    def test_direct_headless_stream_flags_preserve_model_effort_and_argon_print_argument(self):
        for effort in (None, 'medium'):
            with self.subTest(provider='claude', effort=effort):
                child, prompt = self.launch('claude', effort=effort)
                self.assertEqual(child, ['claude', '--dangerously-skip-permissions', '--model', 'claude-opus-5-6', '-p',
                                        *(['--effort', effort] if effort else []), '--setting-sources', 'user',
                                        '--output-format', 'stream-json', '--verbose', prompt])
            with self.subTest(provider='antigravity', effort=effort):
                child, prompt = self.launch('antigravity', effort=effort)
                # Argon-medium carries its effort in the model name (intake 4b6f6d3f):
                # agy rejects --effort for it, so the flag is omitted.
                self.assertEqual(child, ['agy', '--model', self.MODELS['antigravity'], '--dangerously-skip-permissions',
                                        '--output-format', 'stream-json', '-p', prompt])

    def test_local_profile_launch_forwards_stream_flags_and_preserves_first_action(self):
        for provider in self.MODELS:
            for effort in (None, 'medium'):
                with self.subTest(provider=provider, effort=effort):
                    child, _ = self.launch(provider, effort=effort, local=True)
                    flags = [arg.split('=', 1)[1] for arg in child if arg.startswith('--engine-arg=')]
                    # Argon-medium carries its effort in the model name (intake 4b6f6d3f):
                    # agy rejects --effort for it, so the flag is omitted.
                    want_effort = effort and not (provider == 'antigravity' and effort == 'medium')
                    self.assertEqual(flags, ['--model', nl.claude_model_id(self.MODELS[provider]), '--output-format', 'stream-json',
                                             *(['--verbose'] if provider == 'claude' else []),
                                             *(['--setting-sources', 'user'] if provider == 'claude' else []),
                                             *(['--effort', effort] if want_effort else [])])
                    self.assertEqual(child[:3], ['synthetic-aplexer', 'task', 'run'])
                    # Antigravity runs the native engine, not the Hub1 profile (intake cfd5d97a).
                    self.assertNotIn('--profile', child)
                    self.assertEqual(child[child.index('--engine') + 1], provider)

    def test_interactive_provider_argv_keeps_exact_original_bytes(self):
        for effort in (None, 'medium'):
            for provider in self.MODELS:
                with self.subTest(provider=provider, effort=effort):
                    child, prompt = self.launch(provider, effort=effort, interactive=True)
                    prefix = (['claude', '--dangerously-skip-permissions', '--model', 'claude-opus-5-6'] if provider == 'claude'
                              else ['agy', '--model', self.MODELS[provider], '--dangerously-skip-permissions'])
                    trust = (['--settings', json.dumps({'trustedWorkspaces': [self.workspace]}, separators=(',', ':'))]
                             if provider == 'antigravity' else ['--settings', '{"skipDangerousModePermissionPrompt":true}'])
                    # Argon-medium carries its effort in the model name (intake 4b6f6d3f).
                    want_effort = effort and not (provider == 'antigravity' and effort == 'medium')
                    self.assertEqual(child, [*prefix, *(['--effort', effort] if want_effort else []), *trust, *(['--prompt-interactive'] if provider == 'antigravity' else []), prompt])

    def test_headless_and_profile_antigravity_argv_carry_no_trust_settings(self):
        for local in (False, True):
            with self.subTest(local=local):
                child, _ = self.launch('antigravity', effort='medium', local=local)
                self.assertFalse(any('--settings' in arg or 'trustedWorkspaces' in arg for arg in child))


class AntigravityWorkspaceTrustTests(unittest.TestCase):
    """Session-only agy trust is limited to the exact launch directory."""
    MODEL = 'gemini-4-argon-medium'

    def setUp(self):
        parent = Path(__file__).resolve().parents[3] / '.local/tmp'
        parent.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=parent, prefix='agy-trust-')
        self.root = Path(self.temporary.name).resolve()
        self.addCleanup(self.temporary.cleanup)

    @staticmethod
    def settings_of(argv):
        options = argv[:-2] if len(argv) >= 2 and argv[-2] == '--prompt-interactive' else argv
        values = [options[i + 1] for i, arg in enumerate(options[:-1]) if arg == '--settings']
        assert len(values) == 1 and not any(a.startswith('--settings=') for a in options), argv
        return json.loads(values[0])

    def launch(self, workspace, *, interactive=True, effort='medium', provider='antigravity', model=None,
               prompt='do the scoped work'):
        captured = {}
        native_id = 'd6cf9872-8597-48a5-be64-990cdef4db31'
        model = model or self.MODEL

        def runner(argv, **options):
            child = argv[argv.index('--') + 1:]
            captured.update(argv=argv, child=child, options=options)
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'id': native_id, 'tag': 'task-agy-trust', 'workspace': str(workspace), 'command': child}), '')

        adapter = nl.NativeLauncher({'private_provider_homes': False, 'routes': {provider: nl.LOCAL_ROUTES[provider]}},
                                    aplexer='synthetic-aplexer', runner=runner)
        spec = {'workspace': str(workspace), 'engine': provider, 'model': model, 'prompt': prompt,
                'interactive': interactive, 'timeout_seconds': 90, 'operation_id': 'agy-trust-op', 'epoch': 1,
                'effort': effort}
        with mock.patch.object(adapter, 'record_evidence'):
            receipt = adapter.launch('agy-trust', spec)
        return receipt, captured

    def test_interactive_agy_trusts_exactly_the_launch_cwd_and_keeps_identity(self):
        names = ['plain', 'with space', 'ünïcødé-трест', 'quote"and\\back']
        for name in names:
            with self.subTest(name=name):
                workspace = self.root / 'requested-base' / '.local' / 'hub-worktrees' / name
                workspace.mkdir(parents=True)
                receipt, captured = self.launch(workspace)
                argv, child = captured['argv'], captured['child']
                self.assertEqual(argv[argv.index('--cwd') + 1], str(workspace))
                self.assertEqual(argv[argv.index('--workspace') + 1], str(workspace))
                self.assertEqual(self.settings_of(child), {'trustedWorkspaces': [str(workspace)]})
                for implied in (self.root / 'requested-base', self.root, workspace.parent, Path.home()):
                    self.assertNotIn(str(implied), self.settings_of(child)['trustedWorkspaces'])
                self.assertEqual(child[:4], ['agy', '--model', self.MODEL, '--dangerously-skip-permissions'])
                # Argon-medium carries its effort in the model name (intake 4b6f6d3f):
                # agy rejects --effort, so trust settings follow the permissions flag.
                self.assertNotIn('--effort', child)
                self.assertEqual(child[4], '--settings')
                self.assertEqual(child[-2], '--prompt-interactive')
                self.assertTrue(child[-1].startswith('do the scoped work'))
                self.assertEqual(nl.native_command_model(child), self.MODEL)
                self.assertIsNone(nl.command_effort(child))
                self.assertEqual(receipt['session_id'], 'd6cf9872-8597-48a5-be64-990cdef4db31')
                self.assertTrue(receipt['interactive_verified'] and receipt['model_verified'] and receipt['effort_verified'])
                self.assertEqual(captured['options']['cwd'], str(workspace))
                self.assertEqual(captured['options']['env']['PWD'], str(workspace))

    def test_symlinked_launch_spelling_trusts_the_actual_directory_only(self):
        actual = self.root / 'actual'
        actual.mkdir()
        alias = self.root / 'alias'
        alias.symlink_to(actual, target_is_directory=True)
        _, captured = self.launch(alias)
        self.assertEqual(self.settings_of(captured['child']), {'trustedWorkspaces': [str(actual)]})
        self.assertEqual(captured['options']['env']['PWD'], str(actual))

    def test_unverifiable_workspace_is_refused_before_native_start(self):
        file_path = self.root / 'file'
        file_path.write_text('x')
        for value in ('relative/workspace', str(self.root) + '\0x', 7):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'antigravity_workspace_trust_unverified'):
                    nl.antigravity_launch_workspace(value)
        with self.assertRaisesRegex(ValueError, 'antigravity_workspace_trust_unverified'):
            nl.antigravity_launch_workspace(str(self.root / 'missing'))
        with self.assertRaisesRegex(ValueError, 'antigravity_workspace_trust_unverified'):
            nl.antigravity_launch_workspace(str(file_path))

    def test_windows_style_paths_round_trip_through_json_quoting(self):
        path = 'C:\\Users\\Some One\\hub-worktrees\\ünï "q"'
        with mock.patch.object(nl, 'antigravity_launch_workspace', return_value=path):
            argv = nl.antigravity_trust_argv(['agy', '--model', 'm', '--prompt-interactive', 'p'], path)
        self.assertEqual(argv[:3], ['agy', '--model', 'm'])
        self.assertEqual(argv[-2:], ['--prompt-interactive', 'p'])
        self.assertEqual(self.settings_of(argv), {'trustedWorkspaces': [path]})

    def test_existing_inline_settings_are_merged_not_shadowed(self):
        workspace = str(self.root)
        existing = json.dumps({'theme': 'dark', 'ratio': 1.5, 'label': 'ünï "q"', 'nested': {'a': [1, 2]}})
        base = ['agy', '--model', 'm', '--settings', existing, '--effort', 'low', '--prompt-interactive', 'p']
        argv = nl.antigravity_trust_argv(base, workspace)
        self.assertEqual(argv[:3] + argv[5:], base[:3] + base[5:])
        self.assertEqual(self.settings_of(argv), {'theme': 'dark', 'ratio': 1.5, 'label': 'ünï "q"',
                                                  'nested': {'a': [1, 2]}, 'trustedWorkspaces': [workspace]})
        equals = nl.antigravity_trust_argv(['agy', '--settings=' + existing, '--prompt-interactive', 'p'], workspace)
        self.assertEqual(self.settings_of(equals)['theme'], 'dark')
        same = nl.antigravity_trust_argv(['agy', '--settings',
                                          json.dumps({'trustedWorkspaces': [workspace], 'theme': 'dark'}),
                                          '--prompt-interactive', 'p'], workspace)
        self.assertEqual(self.settings_of(same), {'trustedWorkspaces': [workspace], 'theme': 'dark'})

    def test_forged_or_unverifiable_settings_never_widen_trust(self):
        workspace = str(self.root)
        refused = [
            ['agy', '--settings', json.dumps({'trustedWorkspaces': [workspace, str(self.root.parent)]}), 'p'],
            ['agy', '--settings', json.dumps({'trustedWorkspaces': [str(self.root.parent)]}), 'p'],
            ['agy', '--settings', json.dumps({'trustedWorkspaces': True}), 'p'],
            ['agy', '--settings', '/home/someone/.gemini/settings.json', 'p'],
            ['agy', '--settings', '[]', 'p'],
            ['agy', '--settings', '{}', '--settings', '{}', 'p'],
            ['agy', '--settings'],
            ['agy', '--settings', f'{{"trustedWorkspaces":["/evil"],"trustedWorkspaces":["{workspace}"]}}',
             '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"theme":"light","theme":"dark"}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"nested":{"a":1,"a":2}}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"x":NaN}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"x":Infinity}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"x":-Infinity}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"nested":{"x":NaN}}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"nested":[1,Infinity,-Infinity]}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"x":1e500}', '--prompt-interactive', 'p'],
            ['agy', '--settings', '{"nested":[-1e500]}', '--prompt-interactive', 'p'],
        ]
        for argv in refused:
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(ValueError, 'antigravity_settings_unverified'):
                    nl.antigravity_trust_argv(argv, workspace)

    def test_prompt_values_starting_with_flags_are_preserved_verbatim(self):
        workspace = self.root / 'ws-flag-prompt'
        workspace.mkdir()
        fa_text = nl.FIRST_ACTION_INSTRUCTION.format(path=workspace / '.local/first-action-agy-trust.json')
        for prompt_text in (
            '--settings={"theme":"dark"}',
            '--settings=invalid-not-json',
            '--settings',
            '--prompt-interactive',
        ):
            with self.subTest(prompt_text=prompt_text):
                direct_prompt = prompt_text + fa_text
                direct = nl.antigravity_trust_argv(
                    ['agy', '--model', self.MODEL, '--prompt-interactive', direct_prompt], str(workspace))
                self.assertEqual(direct[-2:], ['--prompt-interactive', direct_prompt])
                self.assertEqual(self.settings_of(direct), {'trustedWorkspaces': [str(workspace)]})

                _, captured = self.launch(workspace, prompt=prompt_text)
                child = captured['child']
                self.assertEqual(child[-2:], ['--prompt-interactive', nl.aplexer_prompt(direct_prompt)])
                self.assertEqual(self.settings_of(child), {'trustedWorkspaces': [str(workspace)]})
                self.assertEqual(nl.native_command_model(child), self.MODEL)
                # Argon-medium carries its effort in the model name (intake 4b6f6d3f).
                self.assertIsNone(nl.command_effort(child))

        merged = nl.antigravity_trust_argv(
            ['agy', '--model', self.MODEL, '--settings', '{"theme":"dark"}', '--prompt-interactive', '--settings=bad'],
            str(workspace))
        self.assertEqual(merged[-2:], ['--prompt-interactive', '--settings=bad'])
        self.assertEqual(self.settings_of(merged), {'theme': 'dark', 'trustedWorkspaces': [str(workspace)]})

        without_prompt_pair = nl.antigravity_trust_argv(['agy', '--model', self.MODEL], str(workspace))
        self.assertEqual(without_prompt_pair[:3], ['agy', '--model', self.MODEL])
        self.assertEqual(self.settings_of(without_prompt_pair), {'trustedWorkspaces': [str(workspace)]})

    def test_other_providers_and_headless_agy_argv_are_unchanged(self):
        workspace = self.root / 'ws'
        workspace.mkdir()
        _, captured = self.launch(workspace, provider='claude', model='opus')
        self.assertFalse(any('trustedWorkspaces' in arg for arg in captured['child']))
        self.assertEqual(self.settings_of(captured['child']), {'skipDangerousModePermissionPrompt': True})
        # Headless agy through the local profile path stays byte-identical.
        _, captured = self.launch(workspace, interactive=False)
        self.assertFalse(any('trustedWorkspaces' in arg or '--settings' in arg for arg in captured['child']))


class ManagedClaudeReadinessTests(unittest.TestCase):
    def test_actual_bundled_protocol_rejects_old_pin_then_accepts_exact_repin(self):
        if sys.platform != 'linux':
            self.assertIsNone(nl.NativeLauncher({}).managed_claude_readiness())
            return
        import hashlib
        import zipfile
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temporary:
            root=Path(temporary)
            release=root/('a'*40);release.mkdir(mode=0o700)
            (release/'bin').mkdir(mode=0o700)
            (release/'bin/python').symlink_to(sys.executable)
            current=root/'current';current.symlink_to(release,target_is_directory=True)
            archive=release/'hub.pyz'
            package=Path(__file__).resolve().parents[3]/'host/agent_hub_host'
            with zipfile.ZipFile(archive,'w') as out:
                for file in package.glob('*.py'):
                    out.write(file,'agent_hub_host/'+file.name)
                out.writestr('__main__.py','raise RuntimeError("CLI main must never run")')
            archive.chmod(0o600)
            raw=archive.read_bytes()
            receipt={'host_version':release.name,'artifacts':{'hub.pyz':{'size':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}}}
            (release/'release.json').write_text(json.dumps(receipt))
            (release/'release.json').chmod(0o600)
            profile=root/'profiles/config.toml';profile.parent.mkdir(mode=0o700)
            env={'APLEXER_CONFIG':str(profile)}
            with mock.patch.dict(os.environ,env):
                code=('import sys,json;sys.path.insert(0,sys.argv[1]);'
                      'from agent_hub_host.provisioning import module_command;'
                      'sys.argv[0]=sys.argv[1];print(json.dumps(module_command("execute","hub-claude")))')
                command=json.loads(subprocess.check_output([str(current/'bin/python'),'-I','-S','-c',code,str(archive)],text=True))
                self.assertEqual(command[0],str(release/'bin/python'))
                self.assertEqual(command[1:3],['-I','-S'])
                user_site=root/'untrusted-site';user_site.mkdir()
                sentinel=root/'site-executed'
                (user_site/'sitecustomize.py').write_text('from pathlib import Path;Path('+repr(str(sentinel))+').write_text("unexpected")')
                harmless=[command[0],*command[1:command.index('-c')],'-c','print("isolated-owned-test")']
                probe=subprocess.run(harmless,capture_output=True,text=True,timeout=60,
                                     env={**os.environ,'PYTHONPATH':str(user_site),'HOME':str(root)})
                self.assertEqual(probe.stdout.strip(),'isolated-owned-test');self.assertEqual(probe.returncode,0)
                self.assertFalse(sentinel.exists())
                def publish(argv):
                    profile.write_text('[profiles."hub-hub-claude"]\nengine="claude"\ncommand='+json.dumps(argv)+'\n')
                    profile.chmod(0o600)
                results=[]
                def probe(argv,**kwargs):
                    result=subprocess.run(argv,**kwargs);results.append(result);return result
                adapter=nl.NativeLauncher({},runner=probe)
                # A default-only host has no managed profile yet still needs the verified archive.
                self.assertFalse(profile.exists())
                only=adapter.verified_release_archive(release)
                self.assertEqual(only,{'archive':str(archive),'sha256':receipt['artifacts']['hub.pyz']['sha256']})
                self.assertEqual(results,[],'the archive proof runs no profile probe')
                self.assertIsNone(adapter.managed_claude_readiness(release))
                publish([sys.executable,'-c','raise RuntimeError("old18c")','hub-claude'])
                self.assertIsNone(adapter.managed_claude_readiness(release))
                publish(command)
                ready=adapter.managed_claude_readiness(release)
                self.assertIsNotNone(ready,results[-1].stderr if results else 'probe not reached')
                self.assertEqual(ready['sha256'],receipt['artifacts']['hub.pyz']['sha256'])
                context={'protocol':'hub2-managed-claude-exec-v1','label':'hub-claude','profile':'hub-hub-claude',
                    'account_id':'claude','engine':'claude','model':'opus','effort':'medium','session_id':'packaged',
                    'operation_id':'op-packaged:0','epoch':2,'workspace':str(root),'task_id':'hub2-packaged',
                    'server':'https://hub.test','runtime_deadline':int(time.time()*1000)+60000,'request_digest':'b'*64,
                    'machine_id':'host','exec_archive_sha256':ready['sha256']}
                intent=root/'context.json'
                def check_context():
                    intent.write_text(json.dumps(context));intent.chmod(0o600)
                    code=('import sys;sys.path.insert(0,sys.argv[1]);'
                          'from agent_hub_host.provisioning import managed_claude_context;'
                          'managed_claude_context(["--hub-managed-claude-context="+sys.argv[2]])')
                    return subprocess.run([str(release/'bin/python'),'-I','-S','-c',code,str(archive),str(intent)],
                                          cwd=root,capture_output=True,text=True,timeout=60)
                self.assertEqual(check_context().returncode,0)
                context['exec_archive_sha256']='0'*64
                self.assertNotEqual(check_context().returncode,0)
                publish(command[:-1]+['wrong-label'])
                self.assertIsNone(adapter.managed_claude_readiness(release))
                publish(command)
                archive.write_bytes(raw+b'corruption')
                self.assertIsNone(adapter.managed_claude_readiness(release))
                self.assertIsNone(adapter.verified_release_archive(release))
                archive.write_bytes(raw);archive.chmod(0o666)
                self.assertIsNone(adapter.verified_release_archive(release))

    def test_opt_in_uses_fixed_profile_and_private_context_without_changing_default(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temporary:
            workspace=Path(temporary);journal=SimpleNamespace(directory=workspace/'journal')
            journal.directory.mkdir(mode=0o700)
            adapter=nl.NativeLauncher({},journal=journal,aplexer='synthetic-a')
            spec={'workspace':str(workspace),'operation_id':'op-managed:0','session_id':'managed',
                  'epoch':4,'timeout_seconds':1800,'model':'opus','engine':'claude','effort':'medium',
                  'runtime_deadline':int(time.time()*1000)+60000,'request_digest':'b'*64,'account_id':'claude',
                  'client':SimpleNamespace(base_url='https://hub.test'),'managed_credential_label':'hub-claude','machine_id':'host'}
            with mock.patch.object(adapter,'managed_claude_readiness',return_value={'sha256':'a'*64}):
                argv=adapter.profile_command('hub2-managed',spec,{'provider':'claude','profile':'hub-hub-claude'},'prompt')
            self.assertEqual(argv[argv.index('--profile')+1],'hub-hub-claude')
            markers=[v for v in argv if v.startswith('--engine-arg=--hub-managed-claude-context=')]
            self.assertEqual(len(markers),1)
            path=Path(markers[0].split('=',2)[2]);context=json.loads(path.read_text())
            prompt_path=Path(argv[argv.index('--prompt-file')+1])
            self.assertNotEqual(prompt_path,path)
            self.assertEqual(prompt_path.read_bytes(),b'prompt')
            self.assertEqual(context['account_id'],'claude');self.assertEqual(context['epoch'],4)
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertNotIn('token',repr(context))
            self.assertNotIn('managed_credential_label',adapter.config['routes']['claude'])

    def test_opt_in_remains_profile_based_with_global_private_homes_enabled(self):
        from types import SimpleNamespace
        for private in (False,True):
            with self.subTest(private=private), tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temporary:
                workspace=Path(temporary);journal=SimpleNamespace(directory=workspace/'journal')
                journal.directory.mkdir(mode=0o700)
                captured=[]
                def runner(argv,**kwargs):
                    self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN',kwargs['env'])
                    self.assertNotIn('ANTHROPIC_CUSTOM_KEY',kwargs['env'])
                    self.assertNotIn('HUB2_TOKEN',kwargs['env'])
                    child=argv[argv.index('--')+1:];captured.append(child)
                    return subprocess.CompletedProcess(argv,0,json.dumps({'id':'11111111-2222-4333-8444-555555555555',
                        'tag':'task-hub2-managed','workspace':str(workspace),'command':child}), '')
                adapter=nl.NativeLauncher({'private_provider_homes':private,'routes':{'claude':{'provider':'claude','engine':'claude'}}},
                                         runner=runner,journal=journal,aplexer='synthetic-a')
                spec={'workspace':str(workspace),'operation_id':'op-managed:0','session_id':'managed','epoch':4,
                      'timeout_seconds':1800,'model':'opus','engine':'claude','effort':'medium','prompt':'real task',
                      'interactive':False,'runtime_deadline':int(time.time()*1000)+60000,'request_digest':'b'*64,
                      'account_id':'claude','machine_id':'host','client':SimpleNamespace(base_url='https://hub.test'),
                      'managed_credential_label':'hub-claude'}
                with mock.patch.object(adapter,'managed_claude_readiness',return_value={'sha256':'a'*64}), mock.patch.dict(
                        os.environ,{'CLAUDE_CODE_OAUTH_TOKEN':'synthetic-secret','ANTHROPIC_CUSTOM_KEY':'synthetic-secret','HUB2_TOKEN':'synthetic-host'}):
                    receipt=adapter.launch('hub2-managed',spec)
                self.assertEqual(receipt['session_id'],'11111111-2222-4333-8444-555555555555')
                self.assertEqual(captured[0][:3],['synthetic-a','task','run'])
                self.assertEqual(captured[0][captured[0].index('--profile')+1],'hub-hub-claude')
                self.assertIn('--engine-arg=opus',captured[0])
                prompt_path=Path(captured[0][captured[0].index('--prompt-file')+1])
                context_marker=next(arg for arg in captured[0] if arg.startswith('--engine-arg=--hub-managed-claude-context='))
                context_path=Path(context_marker.split('=',2)[2])
                self.assertNotEqual(prompt_path,context_path)
                expected=nl.aplexer_prompt('real task'+nl.FIRST_ACTION_INSTRUCTION.format(
                    path=workspace/'.local/first-action-hub2-managed.json')).encode()
                self.assertEqual(prompt_path.read_bytes(),expected)
                self.assertEqual(spec['_task_output']['prompt_sha256'],__import__('hashlib').sha256(expected).hexdigest())
                self.assertEqual(json.loads(context_path.read_bytes())['protocol'],'hub2-managed-claude-exec-v1')
                self.assertNotEqual(context_path.read_bytes(),expected)
                self.assertNotIn('provider_home',spec)


class CodexQuotaWrapperLaunchTests(unittest.TestCase):
    """Codex starts only through the maintained quota wrapper; refusals spawn nothing."""
    NATIVE_ID = 'd6cf9872-8597-48a5-be64-990cdef4db31'

    def setUp(self):
        base = Path(__file__).resolve().parents[3] / '.local/tmp'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base, prefix='codex-wrapper-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        os.chmod(self.root, 0o700)
        self.workspace = self.root / 'work'
        self.workspace.mkdir(mode=0o700)
        self.wrapper = self.write_wrapper('launch-codex.sh')
        patcher = mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': str(self.wrapper)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_wrapper(self, name, text=None, mode=0o700):
        path = self.root / name
        path.write_text(text or ('#!/usr/bin/env bash\nset -euo pipefail\nrepo=%s\n'
                                 'python3 "$repo/scripts/quota-gate.py"\nexec %s/codex "$@"\n' % (self.root, self.root)))
        path.chmod(mode)
        return path

    def launch(self, *, interactive, route=None, provider='codex', readiness=True, effort='high'):
        calls = []

        def runner(argv, **options):
            calls.append((argv, options))
            child = argv[argv.index('--') + 1:]
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'id': self.NATIVE_ID, 'tag': 'task-t1', 'workspace': str(self.workspace), 'command': child}), '')
        route = route or ({'provider': provider} if interactive else {'provider': provider, 'profile': 'hub-shared-codex'})
        config = {'routes': {'codex': route}}
        if route.get('profile') is None:
            config['private_provider_homes'] = True
        adapter = nl.NativeLauncher(config, runner=runner)
        spec = {'workspace': str(self.workspace), 'engine': 'codex', 'model': 'gpt-6.1-sol', 'prompt': 'synthetic prompt',
                'interactive': interactive, 'effort': effort, 'timeout_seconds': 600,
                'codex_launch_wrapper': '/offer/supplied/wrapper'}
        proof = {'wrapper': str(self.wrapper.resolve()), 'profile': 'hub-shared-codex'} if readiness else None
        with mock.patch.object(adapter, 'codex_exec_readiness', return_value=proof), \
             mock.patch.object(adapter, 'record_evidence'):
            try:
                adapter.launch('t1', spec)
                error = None
            except RuntimeError as caught:
                error = str(caught)
        return calls, error

    def child(self, calls):
        argv = calls[0][0]
        return argv[argv.index('--') + 1:]

    def test_direct_headless_replaces_only_the_sdk_executable(self):
        calls, error = self.launch(interactive=False, route={'provider': 'codex'})
        self.assertIsNone(error)
        prompt = nl.aplexer_prompt('synthetic prompt' + nl.FIRST_ACTION_INSTRUCTION.format(
            path=self.workspace / '.local/first-action-t1.json'))
        expected = nl.headless_effort_argv('codex', nl.adapter_argv('codex', prompt, 'gpt-6.1-sol'), 'high')
        expected = nl._headless_insert_flags('codex', expected, nl.HEADLESS_OUTPUT_FLAGS.get('codex', ()))
        self.assertEqual(self.child(calls), [str(self.wrapper.resolve())] + expected[1:])
        self.assertNotIn('/offer/supplied/wrapper', ' '.join(calls[0][0]))

    def test_direct_interactive_replaces_only_the_sdk_executable(self):
        calls, error = self.launch(interactive=True, effort='medium')
        self.assertIsNone(error)
        prompt = nl.aplexer_prompt('synthetic prompt' + nl.FIRST_ACTION_INSTRUCTION.format(
            path=self.workspace / '.local/first-action-t1.json'))
        expected = nl.interactive_argv('codex', nl.adapter_argv('codex', prompt, 'gpt-6.1-sol'), prompt,
                                       model='gpt-6.1-sol', effort='medium')
        self.assertEqual(self.child(calls), [str(self.wrapper.resolve())] + expected[1:])
        self.assertIn('-c', self.child(calls))
        self.assertNotIn('exec', self.child(calls))

    def test_profile_route_keeps_task_run_and_propagates_only_the_verified_wrapper(self):
        calls, error = self.launch(interactive=False)
        self.assertIsNone(error)
        argv, options = calls[0]
        child = self.child(calls)
        self.assertEqual(child[1:3], ['task', 'run'])
        self.assertEqual(child[child.index('--profile') + 1], 'hub-shared-codex')
        self.assertNotIn(str(self.wrapper), child, 'the wrapper must not wrap or replace task run')
        self.assertIn('CODEX_LAUNCH_WRAPPER=' + str(self.wrapper.resolve()), argv[:argv.index('--')])
        self.assertNotIn('/offer/supplied/wrapper', ' '.join(argv))

    def test_missing_unsafe_or_incompatible_wrapper_refuses_before_spawn(self):
        raw = '#!/usr/bin/env bash\nset -euo pipefail\nexec %s/codex "$@"\n' % self.root
        cases = {'missing': str(self.root / 'absent.sh'), 'relative': 'launch-codex.sh', 'empty': '',
                 'world-writable': str(self.write_wrapper('open.sh', mode=0o707)),
                 'raw': str(self.write_wrapper('raw.sh', raw)),
                 'no-failclosed': str(self.write_wrapper('loose.sh', '#!/usr/bin/env bash\npython3 quota-gate.py\nexec %s/codex "$@"\n' % self.root))}
        for name, value in cases.items():
            for interactive in (False, True):
                with self.subTest(case=name, interactive=interactive), mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': value}):
                    calls, error = self.launch(interactive=interactive)
                    self.assertEqual(error, 'codex_launch_wrapper_unavailable')
                    self.assertEqual(calls, [])
        # The maintained wrapper itself is never available off Linux.
        with mock.patch.object(nl.sys, 'platform', 'win32'):
            with self.assertRaises(ValueError):
                nl.codex_launch_wrapper()

    def test_profile_not_proven_wrapper_aware_refuses_before_spawn(self):
        calls, error = self.launch(interactive=False, readiness=False)
        self.assertEqual((calls, error), ([], 'codex_launch_wrapper_unavailable'))

    def test_custom_or_substituted_profile_never_proves_readiness(self):
        adapter = nl.NativeLauncher({})
        for profile in ('hub-other-codex', 'hub-codex-orin', None):
            self.assertIsNone(adapter.codex_exec_readiness({'provider': 'codex', 'profile': profile},
                                                           str(self.wrapper.resolve())))

    def test_other_providers_are_unchanged_even_with_a_bad_wrapper(self):
        with mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': '/nonexistent'}):
            calls, error = self.launch(interactive=False, route={'provider': 'zai'})
        self.assertIsNone(error)
        child = self.child(calls)
        self.assertEqual(child[0], 'zcodex')
        self.assertNotIn('CODEX_LAUNCH_WRAPPER', ' '.join(calls[0][0]))
        with mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': '/nonexistent'}):
            calls, error = self.launch(interactive=True, provider='zai')
        self.assertIsNone(error)
        self.assertEqual(self.child(calls)[0], 'zcodex')

    def test_capabilities_do_not_advertise_unusable_codex(self):
        config = {'routes': {'codex': {'provider': 'codex'}, 'opencode': {'provider': 'go'}}}
        with mock.patch.object(nl.shutil, 'which', side_effect=lambda b: '/bin/' + b), \
                mock.patch.object(nl.NativeLauncher, 'codex_exec_readiness', return_value={'ok': 1}):
            self.assertIn('codex', nl.NativeLauncher(config).capabilities())
            with mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': '/nonexistent'}):
                caps = nl.NativeLauncher(config).capabilities()
            self.assertNotIn('codex', caps)
            self.assertIn('opencode', caps)
            custom = {'routes': {'codex': {'provider': 'codex', 'profile': 'hub-custom'}}}
            self.assertNotIn('codex', nl.NativeLauncher(custom).capabilities())

    def test_local_default_headless_runs_native_login_through_wrapper(self):
        """Exit-75 regression (2026-11-23): the default local route never uses the
        legacy managed profile home, whose credential no Hub2 component refreshes."""
        calls = []

        def runner(argv, **options):
            calls.append((argv, options))
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'id': self.NATIVE_ID, 'tag': 'task-t1', 'workspace': str(self.workspace),
                'command': argv[argv.index('--') + 1:]}), '')
        adapter = nl.NativeLauncher({'routes': {'codex': {'provider': 'codex'}}}, runner=runner)
        self.assertEqual(adapter.config['routes']['codex'], nl.LOCAL_ROUTES['codex'])
        self.assertIsNone(adapter.config['routes']['codex'].get('profile'))
        spec = {'workspace': str(self.workspace), 'engine': 'codex', 'model': 'gpt-6.1-sol', 'prompt': 'synthetic prompt',
                'interactive': False, 'effort': 'medium', 'timeout_seconds': 600}
        with mock.patch.object(adapter, 'codex_exec_readiness', return_value=None) as proof, \
                mock.patch.object(adapter, 'record_evidence'):
            adapter.launch('t1', spec)
        proof.assert_not_called()
        child = self.child(calls)
        prompt = nl.aplexer_prompt('synthetic prompt' + nl.FIRST_ACTION_INSTRUCTION.format(
            path=self.workspace / '.local/first-action-t1.json'))
        expected = nl.headless_effort_argv('codex', nl.adapter_argv('codex', prompt, 'gpt-6.1-sol'), 'medium')
        self.assertEqual(child, [str(self.wrapper.resolve())] + expected[1:])
        self.assertNotIn('--profile', child)
        self.assertNotIn('hub-shared-codex', ' '.join(calls[0][0]))
        with mock.patch.object(nl.shutil, 'which', side_effect=lambda b: '/bin/' + b), \
                mock.patch.object(nl.NativeLauncher, 'codex_exec_readiness', return_value=None) as proof:
            self.assertIn('headless', nl.NativeLauncher({'routes': {'codex': {'provider': 'codex'}}}).capabilities()['codex'])
        proof.assert_not_called()

    def test_codex_headless_withdrawn_loudly_when_release_profile_proof_fails(self):
        """A stale headless profile cannot withdraw the separate interactive path."""
        config = {'routes': {'codex': {'provider': 'codex', 'profile': 'hub-shared-codex'}}}
        launcher = nl.NativeLauncher(config)
        with mock.patch.object(nl.shutil, 'which', side_effect=lambda b: '/bin/' + b), \
                mock.patch.object(nl.NativeLauncher, 'codex_exec_readiness', return_value=None) as proof, \
                mock.patch('sys.stderr') as err:
            self.assertEqual(launcher.capabilities()['codex'], {'interactive', 'goal', 'effort'})
            self.assertEqual(launcher.capabilities()['codex'], {'interactive', 'goal', 'effort'})
            shown = ''.join(call.args[0] for call in err.write.call_args_list)
        self.assertEqual(shown.count('ALERT hub2-host: codex_launch_wrapper_unavailable'), 1)
        self.assertIn('profile_release_mismatch', shown)
        self.assertIn('headless capability withdrawn; interactive remains available', shown)
        self.assertEqual(proof.call_count, 1, 'proof is cached between heartbeats')

    def test_stale_headless_profile_preserves_real_interactive_validation_and_launch(self):
        from agent_hub_host.agent import Bridge
        calls = []
        def runner(argv, **options):
            calls.append((argv, options))
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'id': self.NATIVE_ID, 'tag': 'task-t1', 'workspace': str(self.workspace),
                'command': argv[argv.index('--') + 1:]}), '')
        adapter = nl.NativeLauncher({'routes': {'codex': {'provider': 'codex', 'profile': 'hub-shared-codex'}}}, runner=runner)
        bridge = Bridge.__new__(Bridge)
        bridge.launcher, bridge.engines = adapter, ['codex']
        bridge.resolve_workspace = lambda value: self.workspace
        offer = {'session_id': 'interactive-owned', 'operation_id': 'op-interactive', 'epoch': 1,
                 'expires_at': time.time()*1000+60000, 'launch': {
                     'workspace': str(self.workspace), 'engine': 'codex', 'model': 'gpt-6.1-sol',
                     'prompt': 'synthetic source review', 'interactive': True, 'effort': 'medium'}}
        original = set(nl.PROVIDER_CAPABILITIES['codex'])
        with mock.patch.object(nl.shutil, 'which', return_value='/synthetic/binary'), \
                mock.patch.object(adapter, 'codex_exec_readiness', return_value=None) as proof, \
                mock.patch.object(adapter, 'record_evidence'), mock.patch('sys.stderr'):
            spec = bridge.validate_launch(offer)
            self.assertEqual(adapter.launch('t1', spec)['mode'], 'interactive')
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.child(calls)[0], str(self.wrapper.resolve()))
            self.assertNotIn('task', self.child(calls))
            self.assertEqual(proof.call_count, 1, 'interactive launch uses no additional headless proof')
            offer['launch']['interactive'] = False
            with self.assertRaisesRegex(ValueError, 'launcher_capability_unavailable_headless'):
                bridge.validate_launch(offer)
            with self.assertRaisesRegex(RuntimeError, 'codex_launch_wrapper_unavailable'):
                adapter.launch('t1', dict(spec, interactive=False))
            self.assertEqual(len(calls), 1, 'refused headless work must not spawn')
        self.assertEqual(nl.PROVIDER_CAPABILITIES['codex'], original)

    def test_codex_partial_withdrawal_recovers_after_cache_expiry_without_mutating_other_routes(self):
        adapter = nl.NativeLauncher({'routes': {'codex': {'provider': 'codex', 'profile': 'hub-shared-codex'}, 'zai': {'provider': 'zai'}}})
        # The pgx default route joins every local launcher; its headless
        # advertisement needs the hub-pgx-flash profile the up command creates
        # on real hosts. Bless it here so this test counts only the codex
        # withdrawal/recovery alerts it owns.
        real_profile_readiness = adapter.local_profile_readiness
        adapter.local_profile_readiness = lambda route: True if route.get('profile') == 'hub-pgx-flash' else real_profile_readiness(route)
        with mock.patch.object(nl.shutil, 'which', return_value='/synthetic/binary'), \
                mock.patch.object(nl.time, 'monotonic', return_value=1) as clock, \
                mock.patch.object(adapter, 'codex_exec_readiness', return_value=None) as proof, \
                mock.patch('sys.stderr') as err:
            first = adapter.capabilities()
            self.assertNotIn('headless', first['codex'])
            self.assertEqual(first['zai'], nl.PROVIDER_CAPABILITIES['zai'])
            proof.return_value = {'ok': 1}
            clock.return_value = 32
            self.assertEqual(adapter.capabilities()['codex'], nl.PROVIDER_CAPABILITIES['codex'])
            self.assertEqual(adapter.capabilities()['codex'], nl.PROVIDER_CAPABILITIES['codex'])
            shown = ''.join(call.args[0] for call in err.write.call_args_list)
            self.assertEqual(shown.count('ALERT hub2-host:'), 1)
            self.assertEqual(shown.count('RECOVERED hub2-host:'), 1)
            self.assertEqual(proof.call_count, 2)
        with mock.patch.object(nl.shutil, 'which', return_value='/synthetic/binary'), \
                mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': '/nonexistent'}), mock.patch('sys.stderr'):
            self.assertNotIn('codex', adapter.capabilities())
            self.assertEqual(adapter.capabilities()['zai'], nl.PROVIDER_CAPABILITIES['zai'])

    def test_packaged_archive_readiness_requires_wrapper_aware_pin_and_maintained_profile(self):
        if sys.platform != 'linux':
            self.skipTest('Linux wrapper')
        import hashlib
        import zipfile
        release = self.root / ('b' * 40)
        release.mkdir(mode=0o700)
        (release / 'bin').mkdir(mode=0o700)
        (release / 'bin/python').symlink_to(sys.executable)
        archive = release / 'hub.pyz'
        package = Path(__file__).resolve().parents[3] / 'host/agent_hub_host'

        def build(skip=()):
            with zipfile.ZipFile(archive, 'w') as out:
                for file in package.glob('*.py'):
                    out.write(file, 'agent_hub_host/' + file.name)
                out.writestr('__main__.py', 'raise RuntimeError("CLI main must never run")')
            archive.chmod(0o600)
            raw = archive.read_bytes()
            receipt = {'host_version': release.name, 'artifacts': {'hub.pyz': {
                'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}}}
            (release / 'release.json').write_text(json.dumps(receipt))
            (release / 'release.json').chmod(0o600)
        build()
        profile = self.root / 'profiles/config.toml'
        profile.parent.mkdir(mode=0o700)
        code = ('import sys,json;sys.path.insert(0,sys.argv[1]);'
                'from agent_hub_host.provisioning import module_command;'
                'sys.argv[0]=sys.argv[1];print(json.dumps(module_command("execute","shared-codex")))')
        command = json.loads(subprocess.check_output([str(release / 'bin/python'), '-I', '-S', '-c', code, str(archive)], text=True))

        def publish(argv, name='hub-shared-codex'):
            profile.write_text('[profiles."%s"]\nengine="codex"\ncommand=%s\n' % (name, json.dumps(argv)))
            profile.chmod(0o600)
        route = {'provider': 'codex', 'profile': 'hub-shared-codex'}
        wrapper = str(self.wrapper.resolve())
        results = []

        def probe(argv, **kwargs):
            results.append(subprocess.run(argv, **kwargs))
            return results[-1]
        adapter = nl.NativeLauncher({}, runner=probe)
        with mock.patch.dict(os.environ, {'APLEXER_CONFIG': str(profile)}):
            publish(command)
            ready = adapter.codex_exec_readiness(route, wrapper, release)
            self.assertIsNotNone(ready, results[-1].stderr if results else 'probe not reached')
            self.assertEqual(ready['wrapper'], wrapper)
            self.assertIsNone(adapter.codex_exec_readiness(route, str(self.root / 'other-wrapper'), release))
            publish([sys.executable, '-c', 'raise SystemExit(0)', 'shared-codex'])
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release), 'custom profile bypassing gated exec')
            publish(command, 'hub-custom-codex')
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release), 'profile substitution')
            publish(['/tmp/evil-python', *command[1:]])
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release), 'unverified interpreter')
            publish([command[0], '-c', command[2].replace('import os;', f'sys.path.insert(0, {repr(str(self.root / "old.pyz"))}); import os;'), 'shared-codex'])
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release), 'old archive inserted ahead')
            publish([command[0], '-c', command[2].replace('execute()', 'os.system("true"); execute()'), 'shared-codex'])
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release), 'additional statement')
            publish(command)
            # An old pin without the wrapper-aware readiness protocol is refused.
            with zipfile.ZipFile(archive, 'w') as out:
                out.writestr('agent_hub_host/__init__.py', '')
                out.writestr('agent_hub_host/provisioning.py', 'def module_command(*a):\n    return []\n')
            archive.chmod(0o600)
            raw = archive.read_bytes()
            (release / 'release.json').write_text(json.dumps({'host_version': release.name, 'artifacts': {
                'hub.pyz': {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}}}))
            self.assertIsNone(adapter.codex_exec_readiness(route, wrapper, release))

    def test_wrapper_rejects_bypass_scripts(self):
        if sys.platform != 'linux':
            self.skipTest('Linux wrapper')
        bypasses = {
            'shebang-semicolon': '#!/usr/bin/env bash; set -euo pipefail; echo quota-gate.py; exec /synthetic/codex "$@"\n',
            'echo-gate': '#!/usr/bin/env bash\nset -euo pipefail\necho quota-gate.py\nexec /synthetic/codex "$@"\n',
            'conditional-gate': '#!/usr/bin/env bash\nset -euo pipefail\nif false; then python3 /tmp/quota-gate.py; fi\nexec /synthetic/codex "$@"\n',
            'ignored-failure': '#!/usr/bin/env bash\nset -euo pipefail\npython3 /tmp/scripts/quota-gate.py || true\nexec /synthetic/codex "$@"\n',
            'shadowed-python': '#!/usr/bin/env bash\nset -euo pipefail\npython3() { :; }\nrepo=%s\npython3 "$repo/scripts/quota-gate.py"\nexec /synthetic/codex "$@"\n' % self.root,
            'reordered-statements': '#!/usr/bin/env bash\nrepo=%s\npython3 "$repo/scripts/quota-gate.py"\nset -euo pipefail\nexec /synthetic/codex "$@"\n' % self.root,
            'comment-vt-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n# gate disabled\vpython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'comment-ff-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n# gate disabled\fpython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'comment-nel-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n# gate disabled\x85python3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'comment-ls-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n# gate disabled\u2028python3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'comment-ps-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n# gate disabled\u2029python3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'ws-nbsp-smuggle': '#!/usr/bin/env bash\nset -euo pipefail\n\u00a0python3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'ctrl-cr': '#!/usr/bin/env bash\nset -euo pipefail\r\npython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'ctrl-fs': '#!/usr/bin/env bash\nset -euo pipefail\n\x1cpython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'ctrl-del': '#!/usr/bin/env bash\nset -euo pipefail\n# \x7f\npython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
            'ctrl-bom': '#!/usr/bin/env bash\nset -euo pipefail\n\ufeffpython3 /synthetic/quota-gate.py\nexec /synthetic/codex "$@"\n',
        }
        for name, body in bypasses.items():
            bad = self.write_wrapper(f'{name}.sh', text=body)
            with mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': str(bad)}):
                with self.assertRaises(ValueError, msg=name):
                    nl.codex_launch_wrapper()
                calls, error = self.launch(interactive=False)
                self.assertEqual(error, 'codex_launch_wrapper_unavailable', name)
                self.assertEqual(calls, [], name)

    def test_wrapper_accepts_canonical_templates_with_shell_whitespace(self):
        if sys.platform != 'linux':
            self.skipTest('Linux wrapper')
        canonical = {
            'repo-template': (
                '#!/usr/bin/env bash\n'
                '  # maintained comment\n'
                '\tset -euo pipefail\n'
                f'repo={self.root}\n'
                'python3 "$repo/scripts/quota-gate.py"\n'
                f'exec {self.root}/codex "$@"\n'
            ),
            'direct-template': (
                '#!/bin/bash\n'
                'set -euo pipefail\n'
                f'\tpython3 "{self.root}/scripts/quota-gate.py"\n'
                f'exec {self.root}/codex "$@"\n'
            ),
        }
        for name, body in canonical.items():
            good = self.write_wrapper(f'{name}.sh', text=body)
            with mock.patch.dict(os.environ, {'CODEX_LAUNCH_WRAPPER': str(good)}):
                self.assertEqual(nl.codex_launch_wrapper(), good.resolve(), name)


class NoneOutputTest(unittest.TestCase):
    def test_native_treats_none_stdout_and_stderr_as_empty(self):
        result = subprocess.CompletedProcess(['a'], 0, stdout=None, stderr=None)
        launcher = nl.NativeLauncher({}, runner=lambda *a, **k: result)
        out = launcher.native('status', 'x', '--json')
        self.assertEqual((out.stdout, out.stderr), ("", ""))
        self.assertIsNone(launcher.status('x'))


class ProfileCommandUtf8PromptTest(unittest.TestCase):
    def test_profile_command_writes_utf8_prompt_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = nl.NativeLauncher({'routes': {'claude': {'provider': 'claude'}}})
            prompt = 'AC1 «Каждый час смотри чтобы был прогресс» — test'
            spec = {
                'workspace': tmp,
                'engine': 'claude',
                'model': 'opus',
                'timeout_seconds': 600,
                'operation_id': 'op-utf8',
                'epoch': 1,
            }
            real_fdopen = os.fdopen
            seen_encodings = []

            def checked_fdopen(fd, mode='r', *args, **kwargs):
                seen_encodings.append(kwargs.get('encoding'))
                return real_fdopen(fd, mode, *args, **kwargs)

            with mock.patch.object(nl.os, 'fdopen', side_effect=checked_fdopen):
                argv = launcher.profile_command('hub2-utf8', spec, {'provider': 'claude', 'engine': 'claude'}, prompt)
            self.assertTrue(any(enc in ('utf8', 'utf-8') for enc in seen_encodings))
            prompt_file = Path(argv[argv.index('--prompt-file') + 1])
            self.assertEqual(prompt_file.read_text(encoding='utf-8'), prompt)


class AntigravityFirstRunBlockTests(unittest.TestCase):
    def test_detects_onboarding_and_tos_screens_and_ignores_normal_output(self):
        self.assertTrue(nl.detect_antigravity_first_run_block(
            '\x1b[1mWelcome to Antigravity CLI!\x1b[0m Choose your color scheme: > terminal [Next]'))
        self.assertTrue(nl.detect_antigravity_first_run_block(
            'Terms of Service\nPlease review and accept the terms.\n> Accept  Decline  enter Confirm'))
        self.assertTrue(nl.detect_antigravity_first_run_block(
            'Security Notice & Data Use\n[Next] Navigate · enter Confirm'))
        self.assertTrue(nl.detect_antigravity_first_run_block(
            'Welcome to the Antigravity CLI. You are currently not signed in.\nAuthentication required. Please visit the URL to log in:'))
        self.assertFalse(nl.detect_antigravity_first_run_block(''))
        self.assertFalse(nl.detect_antigravity_first_run_block(
            'Accessing workspace: C:\\Users\\User\\git\\agent-desktop\nDo you trust the contents of this project?\n> Yes, I trust this folder'))
        self.assertFalse(nl.detect_antigravity_first_run_block(
            'Checked Terms of Service docs and finished the task cleanly.'))

    def test_reconcile_alerts_and_stops_hung_antigravity_first_run_session(self):
        from agent_hub_host.agent import Bridge, HOST_FAILURE_DETAILS, Journal
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            journal = Journal(root / 'v2-journal.sqlite')
            self.addCleanup(journal.close_thread)
            native_id = '11111111-2222-3333-4444-555555555555'
            killed = {'done': False}
            exited_at = int(time.time() * 1000)

            def runner(argv, **_kwargs):
                if argv[1] == 'status':
                    if killed['done']:
                        row = {'id': native_id, 'tag': 'task-hub2-sess-tos', 'workspace': str(root),
                               'engine': 'antigravity', 'phase': 'exited', 'containment_empty': True,
                               'exit': {'code': 143, 'exited_at_ms': exited_at}}
                    else:
                        row = {'id': native_id, 'tag': 'task-hub2-sess-tos', 'workspace': str(root),
                               'engine': 'antigravity', 'phase': 'running', 'containment_empty': False}
                    return subprocess.CompletedProcess(argv, 0, json.dumps(row), '')
                if argv[1] == 'capture':
                    return subprocess.CompletedProcess(
                        argv, 0, 'Welcome to Antigravity CLI! Choose your color scheme: > terminal [Next]', '')
                if argv[1] == 'kill':
                    killed['done'] = True
                    return subprocess.CompletedProcess(argv, 0, '{}', '')
                return subprocess.CompletedProcess(argv, 0, '{}', '')

            bridge = Bridge(mock.Mock(), journal, [root], ['antigravity'], executable=sys.executable, runner=runner)
            bridge._managed_socket = mock.Mock()
            bridge.launcher.finalize = lambda *_a, **_k: 'finalized'
            with journal.db:
                journal.db.execute(
                    "INSERT INTO launches(operation_id,session_id,epoch,digest,workspace,tag,native_id,state,interactive,runtime_deadline,native_dispatch_started) "
                    "VALUES(?,?,?,?,?,?,?,'running',1,?,1)",
                    ('op-tos', 'sess-tos', 1, 'd' * 64, str(root), 'task-hub2-sess-tos', native_id, exited_at + 60000))
            with self.assertLogs('agent_hub_host.agent', level='ERROR') as logs:
                bridge.reconcile()
            self.assertTrue(any('FIRST-RUN BLOCKED' in line and 'antigravity_first_run_blocked' in line for line in logs.output))
            frame = json.loads(bridge._managed_socket.send.call_args.args[0])
            self.assertEqual(frame['type'], 'host.error')
            self.assertEqual(frame['stage'], 'host_runtime')
            self.assertEqual(frame['reason'], 'antigravity_first_run_blocked')
            self.assertEqual(frame['detail'], HOST_FAILURE_DETAILS['antigravity_first_run_blocked'])
            self.assertTrue(killed['done'])
            outbox = journal.db.execute("SELECT payload FROM outbox WHERE key='finish:op-tos'").fetchone()
            self.assertIsNotNone(outbox)
            payload = json.loads(outbox['payload'])
            self.assertEqual(payload['failure_reason'], 'antigravity_first_run_blocked')
            self.assertEqual(payload['detail'], HOST_FAILURE_DETAILS['antigravity_first_run_blocked'])
            self.assertNotIn('launch_failed', payload)


class AplexerSiblingBinaryTests(unittest.TestCase):
    """Intake 4b6f6d3f: the Windows installer drops the aplexer release bin from
    PATH; agy ships there, so antigravity must still be found and advertised."""

    def test_agy_beside_aplexer_is_advertised_and_launched_without_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'releases' / 'r1' / 'bin'
            bin_dir.mkdir(parents=True)
            aplexer = bin_dir / 'a'
            agy = bin_dir / ('agy.exe' if os.name == 'nt' else 'agy')
            for path in (aplexer, agy):
                path.write_text('#!/bin/sh\nexit 0\n')
                path.chmod(0o700)
            launcher = nl.NativeLauncher({}, aplexer=str(aplexer))
            with mock.patch.object(nl.shutil, 'which', return_value=None), \
                 mock.patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}):
                self.assertEqual(launcher.engine_binary('antigravity'), str(agy))
                self.assertIn('antigravity', launcher.capabilities())
                self.assertIsNone(launcher.engine_binary('zai'))

    def test_path_binary_wins_and_missing_sibling_stays_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            aplexer = Path(tmp) / 'a'
            aplexer.write_text('#!/bin/sh\nexit 0\n')
            aplexer.chmod(0o700)
            launcher = nl.NativeLauncher({}, aplexer=str(aplexer))
            with mock.patch.object(nl.shutil, 'which', return_value=None):
                self.assertIsNone(launcher.engine_binary('antigravity'))
                self.assertNotIn('antigravity', launcher.capabilities())
            with mock.patch.object(nl.shutil, 'which', return_value='/opt/agy'):
                self.assertEqual(launcher.engine_binary('antigravity'), '/opt/agy')


class GoBinaryAndPreflightTests(unittest.TestCase):
    def test_resolve_engine_binary_finds_managed_opencode_without_shell_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = Path(tmp) / 'managed'
            opencode = managed / 'shared-go-rev1/engine/node_modules/@opencode/cli-linux-x64/bin/opencode'
            opencode.parent.mkdir(parents=True)
            opencode.write_text('#!/bin/sh\nexit 0\n')
            opencode.chmod(0o700)
            with mock.patch.object(nl.shutil, 'which', return_value=None), \
                 mock.patch.dict(os.environ, {'AGENT_HUB_MANAGED_DIR': str(managed), 'PATH': '/usr/bin:/bin'}):
                self.assertEqual(nl.resolve_engine_binary('go'), str(opencode))

    def test_resolve_engine_binary_finds_nvm_opencode_without_shell_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            nvm_bin = home / '.nvm/versions/node/v24.13.1/bin/opencode'
            nvm_bin.parent.mkdir(parents=True)
            nvm_bin.write_text('#!/bin/sh\nexit 0\n')
            nvm_bin.chmod(0o700)
            with mock.patch.object(nl.shutil, 'which', return_value=None), \
                 mock.patch.object(Path, 'home', return_value=home), \
                 mock.patch.dict(os.environ, {'AGENT_HUB_MANAGED_DIR': str(home / 'none'), 'PATH': '/usr/bin:/bin'}):
                self.assertEqual(nl.resolve_engine_binary('go'), str(nvm_bin))

    def test_broken_shared_go_launcher_withdraws_headless_and_refuses_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = root / 'engine-launch/shared-go.sh'
            launcher.parent.mkdir(parents=True)
            missing_python = root / 'releases/deleted/bin/python'
            launcher.write_text('#!/bin/sh\nexec ' + str(missing_python) + ' -c "pass" "$@"\n')
            launcher.chmod(0o700)
            config = root / 'config.toml'
            config.write_text('[profiles.hub-shared-go]\nengine = "opencode"\ncommand = ["'
                              + str(launcher) + '", "shared-go"]\n')
            adapter = nl.NativeLauncher({'private_provider_homes': False,
                                         'routes': {'go': nl.LOCAL_ROUTES['go']}},
                                        aplexer='synthetic-aplexer', runner=lambda *a, **k: None)
            with mock.patch.dict(os.environ, {'APLEXER_CONFIG': str(config)}), \
                 mock.patch.object(nl, 'resolve_engine_binary', return_value='/usr/local/bin/opencode'):
                caps = adapter.capabilities()
                self.assertEqual(caps.get('go'), {'interactive'})
                with self.assertRaisesRegex(RuntimeError, '^engine_binary_unavailable$'):
                    adapter.launch('task-go-broken', {
                        'workspace': str(root), 'engine': 'go', 'model': nl.OPENCODE_MODEL,
                        'prompt': 'do work', 'interactive': False, 'timeout_seconds': 90,
                    })

    def test_stable_go_launcher_without_release_path_keeps_headless(self):
        # Intake 7e6c099a AC2: the managed launcher survives release changes.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            opencode = root / 'bin' / 'opencode'
            opencode.parent.mkdir(parents=True)
            opencode.write_text('#!/bin/sh\nexit 0\n')
            opencode.chmod(0o700)
            launcher = root / 'engine-launch/shared-go.sh'
            launcher.parent.mkdir(parents=True)
            launcher.write_text('#!/bin/sh\n# Managed Go launcher (intake 7e6c099a)\n'
                                'exec ' + str(opencode) + ' "$@"\n')
            launcher.chmod(0o700)
            body = launcher.read_bytes().decode()
            self.assertNotIn('releases/', body)
            self.assertIsNone(__import__('re').search(r'[0-9a-f]{40}', body))
            config = root / 'config.toml'
            config.write_text('[profiles.hub-shared-go]\nengine = "opencode"\ncommand = ["'
                              + str(launcher) + '"]\n')
            adapter = nl.NativeLauncher({'private_provider_homes': False,
                                         'routes': {'go': nl.LOCAL_ROUTES['go']}},
                                        aplexer='synthetic-aplexer', runner=lambda *a, **k: None)
            with mock.patch.dict(os.environ, {'APLEXER_CONFIG': str(config)}):
                self.assertTrue(adapter.go_profile_readiness({'provider': 'go', 'profile': 'hub-shared-go'}))
                self.assertIn('headless', adapter.capabilities().get('go', set()))

    def test_local_antigravity_defaults_to_native_engine_not_hub1_profile(self):
        # Intake cfd5d97a: Hub2 never re-provisions the Hub1 managed profile.
        self.assertEqual(nl.LOCAL_ROUTES['antigravity'], {'provider': 'antigravity', 'engine': 'antigravity'})
        adapter = nl.NativeLauncher({'private_provider_homes': False}, aplexer='synthetic-aplexer')
        self.assertNotIn('profile', adapter.config['routes']['antigravity'])

    def test_missing_local_profile_withdraws_headless_and_refuses_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'config.toml'
            config.write_text('[profiles.hub-hub-claude]\nengine = "claude"\n')
            dispatched = []
            adapter = nl.NativeLauncher({'private_provider_homes': False,
                                         'routes': {'antigravity': {'provider': 'antigravity', 'profile': 'hub-hub-antigravity'}}},
                                        aplexer='synthetic-aplexer', runner=lambda *a, **k: dispatched.append(a))
            from agent_hub_host import github_auth
            with mock.patch.dict(os.environ, {'APLEXER_CONFIG': str(config)}), \
                 mock.patch.object(github_auth, 'worker_env', return_value={}), \
                 mock.patch.object(nl, 'resolve_engine_binary', return_value='/usr/local/bin/agy'):
                self.assertFalse(adapter.local_profile_readiness(adapter.config['routes']['antigravity']))
                self.assertEqual(adapter.capabilities().get('antigravity'), {'interactive', 'effort'})
                with self.assertRaisesRegex(RuntimeError, '^engine_binary_unavailable reason=profile_missing$'):
                    adapter.launch('task-agy-profile-missing', {
                        'workspace': str(root), 'engine': 'antigravity', 'model': 'gemini-4-neon-medium',
                        'prompt': 'do work', 'interactive': False, 'timeout_seconds': 90,
                    })
                self.assertEqual(dispatched, [])
                config.write_text('[profiles.hub-hub-antigravity]\nengine = "antigravity"\n')
                adapter._profile_ready_cache.clear()
                self.assertTrue(adapter.local_profile_readiness(adapter.config['routes']['antigravity']))
                self.assertIn('headless', adapter.capabilities().get('antigravity'))

    def test_profile_refusal_and_start_failure_keep_typed_host_facts(self):
        from agent_hub_host.agent import closed_host_failure
        self.assertEqual(closed_host_failure(RuntimeError('engine_binary_unavailable reason=profile_missing')),
                         ('engine_binary_unavailable',
                          'Engine binary or managed launcher is unavailable on this host. (reason=profile_missing)'))
        stderr = ('a: startup failed: worker startup failed: limits fail closed: timed out waiting for systemd scope '
                  'aplexer-workload-x.scope to appear; containment cleanup unproven')
        self.assertEqual(nl.native_start_failure_class(stderr, 1), 'startup_containment_unconfirmed')
        self.assertEqual(nl.native_start_failure_class('a: startup failed: worker startup failed: boom', 1), 'worker_startup_failed')
        self.assertEqual(nl.native_start_failure_class('a: startup failed: bad --cwd', 1), 'start_failed')
        self.assertEqual(nl.native_start_failure_class('warning: workspace /x is busy', 2), 'start_exit_nonzero')
        self.assertEqual(nl.native_start_failure_class('', 2), 'start_exit_nonzero')
        self.assertEqual(nl.native_start_failure_class(stderr, 0), 'start_output_oversized')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def runner(argv, **options):
                return subprocess.CompletedProcess(argv, 1, '', stderr + ' /home/secret/path')
            adapter = nl.NativeLauncher({'private_provider_homes': True, 'routes': {'claude': {'provider': 'claude'}}},
                                        aplexer='synthetic-aplexer', runner=runner)
            from agent_hub_host import github_auth, zai_diagnostic_selector
            with mock.patch.object(nl, 'resolve_engine_binary', return_value='/usr/local/bin/claude'), \
                 mock.patch.object(github_auth, 'worker_env', return_value={}), \
                 mock.patch.object(zai_diagnostic_selector, 'prepare', return_value=None), \
                 mock.patch.object(adapter, 'record_evidence', create=True):
                with self.assertRaises(RuntimeError) as raised:
                    adapter.launch('task-start-refused', {
                        'workspace': str(root), 'engine': 'claude', 'model': 'sonnet',
                        'prompt': 'do work', 'interactive': False, 'timeout_seconds': 90,
                    })
            self.assertEqual(str(raised.exception), 'native_start_refused reason=startup_containment_unconfirmed exit_code=1')
            reason, detail = closed_host_failure(raised.exception)
            self.assertEqual(reason, 'native_start_refused')
            self.assertEqual(detail, 'Launch preparation was refused. (reason=startup_containment_unconfirmed exit_code=1)')
            self.assertNotIn('/home/secret', detail)

    def test_non_local_launch_refuses_missing_binary_and_uses_resolved_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = nl.NativeLauncher({'private_provider_homes': True,
                                         'routes': {'go': {'provider': 'go'}}},
                                        aplexer='synthetic-aplexer')
            with mock.patch.object(nl, 'resolve_engine_binary', return_value=None):
                with self.assertRaisesRegex(RuntimeError, '^engine_binary_unavailable$'):
                    adapter.launch('task-go-missing', {
                        'workspace': str(root), 'engine': 'go', 'model': nl.OPENCODE_MODEL,
                        'prompt': 'do work', 'interactive': False, 'timeout_seconds': 90,
                    })
