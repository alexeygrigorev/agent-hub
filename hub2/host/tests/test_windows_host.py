"""Intake 41ef7048: the Windows Hub2 host refused launches silently.

serve.log stayed empty, the refusal reason was a bare `forbidden`, and the host
had no supported install/update path or reported release identity.
"""
import contextlib
import csv
import hashlib
import io
import re
import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agent_hub_host import client, windows_host
from agent_hub_host.agent import Bridge
from agent_hub_host.cli import main
from agent_hub_host.client import ApiError

ENROLLED = {'server': 'https://hub.example', 'token': 'x' * 40, 'machine_id': 'DESKTOP-FP4OP26',
            'roots': ['C:\\Users\\User\\work'], 'engines': ['codex', 'claude'],
            'launcher': {'private_provider_homes': True, 'aplexer': 'C:\\a.exe'}}


class Response(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def opener_for(files):
    def opener(url, timeout):
        name = url.rsplit('/', 1)[1]
        return Response(files[name], url)
    return opener


def release_files(installer=b'# installer\n', record=None):
    version = 'a' * 40
    manifest = {'host_version': version, 'artifacts': {
        'host-install.ps1': record or {'sha256': hashlib.sha256(installer).hexdigest(), 'size': len(installer)}}}
    return version, {'host-release.json': json.dumps(manifest).encode(), 'host-install.ps1': installer}


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.saved = (self.root.handlers[:], self.root.level)
        self.root.handlers = []

    def tearDown(self):
        for handler in self.root.handlers:
            handler.close()
        self.root.handlers, level = self.saved
        self.root.setLevel(level)

    def test_serve_log_file_receives_errors_and_stderr_too(self):
        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'nested' / 'serve.log'
            self.assertEqual(windows_host.configure_logging(path, stream=stream), path)
            windows_host.configure_logging(path, stream=stream)  # idempotent stderr handler
            logging.getLogger('agent_hub_host.agent').error('LAUNCH REFUSED session=s1 reason=host_not_approved')
            for handler in self.root.handlers:
                handler.flush()
            self.assertIn('LAUNCH REFUSED session=s1 reason=host_not_approved', path.read_text())
            for handler in [h for h in self.root.handlers if isinstance(h, logging.FileHandler)]:
                handler.close()  # Windows cannot delete an open log file
                self.root.removeHandler(handler)
        self.assertEqual(stream.getvalue().count('LAUNCH REFUSED'), 1)

    def test_default_log_file_only_on_windows(self):
        windows = SimpleNamespace(name='nt', environ={'LOCALAPPDATA': '/tmp/local'})
        with patch.object(windows_host, 'os', windows):
            self.assertEqual(windows_host.default_log_file(), Path('/tmp/local/agent-hub2/serve.log'))
        with patch.object(windows_host, 'os', SimpleNamespace(name='posix', environ={})):
            self.assertIsNone(windows_host.default_log_file())


class LaunchRefusalLogTests(unittest.TestCase):
    def test_refusal_names_session_stage_and_typed_reason(self):
        bridge = object.__new__(Bridge)
        bridge.offer = Mock(side_effect=ApiError('Hub HTTP 403', status=403, code='host_not_approved'))
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE launches(operation_id,session_id,epoch,state,native_dispatch_started)')
        bridge.journal = SimpleNamespace(db=db)
        socket = Mock()
        offer = {'session_id': '4a6cdeea', 'operation_id': 'op-1', 'epoch': 3}
        with self.assertLogs('agent_hub_host.agent', level='ERROR') as logs:
            bridge.dispatch({'type': 'session.offer', 'offer': offer}, socket, None)
        refusal = [line for line in logs.output if 'LAUNCH REFUSED' in line]
        self.assertEqual(len(refusal), 1)
        self.assertIn('session=4a6cdeea', refusal[0])
        self.assertIn('stage=host_launch reason=host_not_approved', refusal[0])
        frame = json.loads(socket.send.call_args.args[0])
        self.assertEqual((frame['reason'], frame['stage'], frame['epoch']), ('host_not_approved', 'host_launch', 3))


class CredentialModeTests(unittest.TestCase):
    def test_modes_round_trip_without_touching_other_launcher_settings(self):
        local = windows_host.set_credential_mode(ENROLLED, 'local')
        self.assertEqual(windows_host.credential_mode(local), 'local')
        self.assertEqual(local['launcher'], {'aplexer': 'C:\\a.exe'})
        central = windows_host.set_credential_mode(local, 'central')
        self.assertEqual(central['launcher'], {'aplexer': 'C:\\a.exe', 'private_provider_homes': True})
        bare = windows_host.set_credential_mode({**ENROLLED, 'launcher': {'private_provider_homes': True}}, 'local')
        self.assertNotIn('launcher', bare)
        with self.assertRaises(ValueError):
            windows_host.set_credential_mode({}, 'local')
        with self.assertRaises(ValueError):
            windows_host.set_credential_mode(ENROLLED, 'shared')

    def test_cli_credential_mode_and_version(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'v2.json'
            config.write_text(json.dumps(ENROLLED))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(['--config', str(config), 'credential-mode']), 0)
                self.assertEqual(main(['--config', str(config), 'credential-mode', 'local']), 0)
                with patch.object(windows_host, 'host_release', return_value=('b' * 40, 1)):
                    self.assertEqual(main(['--config', str(config), 'version']), 0)
            lines = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual(lines[0], {'credential_mode': 'central', 'restart_required': False})
            self.assertEqual(lines[1], {'credential_mode': 'local', 'restart_required': True})
            self.assertEqual(lines[2], {'host_version': 'b' * 40, 'protocol_version': 1,
                                        'machine_id': 'DESKTOP-FP4OP26', 'credential_mode': 'local'})
            saved = json.loads(config.read_text())
            self.assertEqual(saved['token'], ENROLLED['token'])
            self.assertNotIn('private_provider_homes', saved.get('launcher', {}))


class WindowsSelfUpdateTests(unittest.TestCase):
    def test_verified_installer_checks_manifest_digest_and_size(self):
        version, files = release_files()
        self.assertEqual(windows_host.verified_installer('https://hub.example', opener_for(files)),
                         (version, files['host-install.ps1']))
        tampered = dict(files, **{'host-install.ps1': b'# evil!!!!!\n'})
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            windows_host.verified_installer('https://hub.example', opener_for(tampered))
        _, old = release_files()
        old['host-release.json'] = json.dumps({'host_version': version, 'artifacts': {}}).encode()
        with self.assertRaisesRegex(ValueError, 'no Windows host installer'):
            windows_host.verified_installer('https://hub.example', opener_for(old))
        with self.assertRaisesRegex(ValueError, 'HTTPS'):
            windows_host.verified_installer('http://hub.example', opener_for(files))

    def test_self_update_starts_detached_installer_in_update_mode(self):
        version, files = release_files()
        spawn = Mock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(windows_host, 'state_root', return_value=Path(directory)), \
                patch.object(windows_host, 'host_release', return_value=('c' * 40, 1)):
            out = io.StringIO()
            self.assertEqual(windows_host.windows_self_update('https://hub.example/', opener=opener_for(files),
                                                              spawn=spawn, out=out), 0)
            argv = spawn.call_args.args[0]
            self.assertEqual(argv[:2], ['powershell.exe', '-NoProfile'])
            script = Path(argv[argv.index('-File') + 1])
            self.assertEqual(script.read_bytes(), files['host-install.ps1'])
            env = spawn.call_args.kwargs['env']
            self.assertEqual((env['HUB2_INSTALL_MODE'], env['HUB_BASE_URL'], env['HUB2_EXPECTED_HOST_VERSION']),
                             ('update', 'https://hub.example', version))
            self.assertEqual(json.loads(out.getvalue())['host_version'], version)

    def test_self_update_installer_breaks_away_from_the_scheduled_task_job(self):
        # Intake 4b6f6d3f AC7: Task Scheduler ends the action's job; the detached
        # installer must break away or it dies before logging anything.
        version, files = release_files()
        spawn = Mock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(windows_host, 'state_root', return_value=Path(directory)), \
                patch.object(windows_host, 'host_release', return_value=('c' * 40, 1)):
            windows_host.windows_self_update('https://hub.example', opener=opener_for(files), spawn=spawn, out=io.StringIO())
        self.assertEqual(spawn.call_count, 1)
        self.assertTrue(spawn.call_args.kwargs['creationflags'] & windows_host.CREATE_BREAKAWAY_FROM_JOB)
        # Intake 36d3b5ec: a console-less (DETACHED_PROCESS) powershell.exe exits
        # 0 without running the script; it needs a hidden console instead.
        self.assertTrue(spawn.call_args.kwargs['creationflags'] & windows_host.CREATE_NO_WINDOW)
        self.assertFalse(spawn.call_args.kwargs['creationflags'] & windows_host.DETACHED_PROCESS)
        # A job that forbids breakaway refuses the spawn; fall back without it.
        spawn = Mock(side_effect=[PermissionError(5, 'Access is denied'), None])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(windows_host, 'state_root', return_value=Path(directory)), \
                patch.object(windows_host, 'host_release', return_value=('c' * 40, 1)):
            self.assertEqual(windows_host.windows_self_update('https://hub.example', opener=opener_for(files),
                                                              spawn=spawn, out=io.StringIO()), 0)
        self.assertEqual(spawn.call_count, 2)
        self.assertFalse(spawn.call_args.kwargs['creationflags'] & windows_host.CREATE_BREAKAWAY_FROM_JOB)
        # The fallback keeps the hidden console too, or the installer never runs.
        self.assertTrue(spawn.call_args.kwargs['creationflags'] & windows_host.CREATE_NO_WINDOW)
        self.assertFalse(spawn.call_args.kwargs['creationflags'] & windows_host.DETACHED_PROCESS)

    def test_self_update_is_a_no_op_when_current(self):
        version, files = release_files()
        spawn = Mock()
        with patch.object(windows_host, 'host_release', return_value=(version, 1)):
            out = io.StringIO()
            self.assertEqual(windows_host.windows_self_update('https://hub.example', opener=opener_for(files),
                                                              spawn=spawn, out=out), 0)
        spawn.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())['reason'], 'already_current')


class InstallerScriptTests(unittest.TestCase):
    """Static guards for deploy/host-install.ps1 (parsed by PowerShell on the Windows CI runner)."""
    SCRIPT = Path(__file__).resolve().parents[3] / 'deploy/host-install.ps1'

    def test_installer_keeps_serve_running_and_never_targets_worker_processes(self):
        text = self.SCRIPT.read_text(encoding='utf-8')
        for needle in ("$TaskName = 'AgentHub2Host'", "$UpdateTaskName = 'AgentHub2HostUpdate'",
                       '-ExecutionTimeLimit ([TimeSpan]::Zero)', 'serve --aplexer',
                       '--log-file', 'self-update', "AgentHubController-*", "'retired-by-hub2'",
                       "Get-Verified 'host-install.ps1'", '/api/fleet/routing/self'):
            self.assertIn(needle, text)
        self.assertNotRegex(text, r'(?im)^\s*param\s*\(', 'must run under irm | iex')
        self.assertNotRegex(text, r'(?i)Stop-Process[^\n]*(codex|claude)')
        self.assertNotRegex(text, r'(?i)Unregister-ScheduledTask')
        # Only the throwaway preflight venv and this run's own failed protected
        # venv stage are ever deleted; a replaced venv is retained.
        self.assertEqual(set(re.findall(r'Remove-Item -LiteralPath (\$\w+)', text)), {'$Preflight', '$stage'})
        self.assertIn("$tag -like 'hub-controller-*' -and $engine -eq 'shell'", text)
        self.assertIn('--workspace ("home=" + $workspaceRoot)', text)

    def test_serve_is_stopped_only_after_a_preflight_install_and_pip_is_ensured(self):
        text = self.SCRIPT.read_text(encoding='utf-8')
        self.assertLess(text.index("'preflight install succeeded'"), text.index('\nStop-Hub2Host'))
        self.assertIn("'ensurepip'", text)
        self.assertIn('New-Venv $Path -Clear', text)
        # A failure after serve was stopped restarts it.
        self.assertIn('Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue', text)

    def test_host_task_restarts_a_dead_runner_within_a_minute(self):
        # Intake 6fef31d5: the runner exited 0 and AgentHub2Host stayed Ready.
        text = self.SCRIPT.read_text(encoding='utf-8')
        self.assertIn('-RepetitionInterval (New-TimeSpan -Minutes 1)', text)
        self.assertIn('-Trigger @((New-ScheduledTaskTrigger -AtLogOn -User $user), $watchdog)', text)
        self.assertIn('-MultipleInstances IgnoreNew', text)
        self.assertIn('SetConsoleCtrlHandler([IntPtr]::Zero, $true)', text)
        # Disabled while the venv is replaced, re-enabled on failure.
        self.assertLess(text.index('Disable-ScheduledTask -TaskName $TaskName'), text.index('Stop-ScheduledTask -TaskName $TaskName'))
        self.assertIn('Enable-ScheduledTask -TaskName $TaskName', text)

    def test_survivor_controller_session_is_escalated_and_fatal(self):
        text = self.SCRIPT.read_text(encoding='utf-8')
        self.assertIn("'taskkill.exe'", text)
        self.assertIn('still running and holds journal', text)


class WindowsCompanionInstallerContracts(unittest.TestCase):
    def test_installer_uses_exact_manifest_and_selected_bounded_interpreter(self):
        source = (Path(__file__).resolve().parents[3] / 'deploy/host-install.ps1').read_text()
        self.assertIn("Get-Verified 'hub.pyz'", source)
        self.assertIn('$companionManifestSha = (Get-FileHash', source)
        self.assertIn('$info.FileName = $VenvPython', source)
        self.assertIn('$info.UseShellExecute = $false', source)
        self.assertIn('from agent_hub_host.windows_release import main; main()', source)
        self.assertIn('$process.WaitForExit(30000)', source)
        self.assertIn('$process.WaitForExit(2000)', source)
        self.assertIn('no consumer activated', source)

    def test_installer_auto_rolls_operator_cli_and_updates_user_path(self):
        source = (Path(__file__).resolve().parents[3] / 'deploy/host-install.ps1').read_text(encoding='utf-8')
        for needle in ('function Install-OperatorCli', "Join-Path $Root 'cli'", "'hub.pyz'",
                       "'hub.cmd'", "Join-Path $env:USERPROFILE '.local\\bin\\hub'",
                       "Programs\\agent-hub\\releases\\", "SetEnvironmentVariable('Path'",
                       'operator_cli=updated'):
            self.assertIn(needle, source)

    def test_installer_forwards_shadowing_legacy_v1_hub_launcher(self):
        # Intake 4b6f6d3f AC8: the v1 release bin is prepended to worker PATH, so its
        # agent_hub_host.cli hub.cmd shadowed Hub2; only that launcher is forwarded.
        source = (Path(__file__).resolve().parents[3] / 'deploy/host-install.ps1').read_text(encoding='utf-8')
        body = source[source.index('function Install-OperatorCli'):source.index('operator_cli=updated')]
        for needle in ("Join-Path $env:LOCALAPPDATA 'Programs\\agent-hub\\releases'", "'bin\\hub.cmd'",
                       "-notmatch 'agent_hub_host\\.cli'", "$legacyHub + '.v1'",
                       '-I -S `"$targetArchive`" %*', 'operator_cli=legacy_v1_launcher_forwarded'):
            self.assertIn(needle, body)
        self.assertLess(body.index('$targetArchive = Join-Path'), body.index('$legacyReleases'))


class InstallerProtectedReleaseInputs(unittest.TestCase):
    """Intake 2699b8d7: the publisher refused code_writer on DESKTOP-FP4OP26.

    The venv launcher, pyvenv.cfg and the retained manifest/hub.pyz inherited a
    foreign local principal's write/delete grant from the agent-hub2 root.
    The installer must create its own protected staging and venv instead of
    rewriting any existing ACL.
    """
    SCRIPT = Path(__file__).resolve().parents[3] / 'deploy/host-install.ps1'

    def test_release_inputs_and_venv_come_from_new_protected_directories(self):
        text = self.SCRIPT.read_text(encoding='utf-8')
        self.assertIn("$Staging = Join-Path $Root ('tmp\\release-' + [guid]::NewGuid().ToString('N'))", text)
        self.assertLess(text.index('New-ProtectedDirectory $Staging'), text.index('Invoke-WebRequest -UseBasicParsing -Uri ($Base + \'/cli/host-release.json\')'))
        self.assertIn("$companionManifest = Join-Path $Staging 'host-release.json'", text)
        self.assertIn('$download = $Staging', text)
        self.assertIn('[System.IO.Directory]::CreateDirectory($Path, $security)', text)
        self.assertIn('$security.SetAccessRuleProtection($true, $false)', text)
        # Built before the daemon stops; activated only after; rollback kept.
        self.assertLess(text.index('$protectedStage = New-ProtectedVenvStage'), text.index('\nStop-Hub2Host'))
        self.assertLess(text.index('\nStop-Hub2Host'), text.index('Use-ProtectedVenv $protectedStage'))
        self.assertLess(text.index('Use-ProtectedVenv $protectedStage'), text.index('try { Publish-CredentialArtifacts }'))
        self.assertIn('Move-Item -LiteralPath $retired -Destination $Venv', text)
        # Never an ACL write on an existing object or shared directory.
        self.assertNotRegex(text, r'(?i)\b(Set-Acl|icacls|SetAccessControl|takeown|cacls)\b')

    @unittest.skipUnless(os.name == 'nt', 'real Windows ACLs')
    def test_installer_functions_satisfy_the_release_code_trust_contract_on_windows(self):
        import shutil
        import subprocess
        import sys
        from agent_hub_host import windows_release as release
        engines = [exe for exe in ('powershell.exe', 'pwsh.exe') if shutil.which(exe)]
        self.assertIn('powershell.exe', engines)
        for engine in engines:
            with self.subTest(engine=engine):
                root = Path(tempfile.mkdtemp(prefix='hub2-acl-')).resolve()
                self.addCleanup(shutil.rmtree, root, True)
                # The DESKTOP-FP4OP26 shape: an inheritable foreign write/delete
                # grant (BUILTIN\Users, never a trusted SID) above the install.
                subprocess.run(['icacls', str(root), '/grant', '*S-1-5-32-545:(OI)(CI)M'],
                               check=True, capture_output=True)
                body = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:HUB2_TEST_INSTALLER, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'installer does not parse' }
$names = 'Get-TrustedSids', 'Test-ProtectedDirectory', 'New-ProtectedDirectory'
foreach ($f in $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $names -contains $n.Name }, $true)) {
  . ([ScriptBlock]::Create($f.Extent.Text))
}
$T = $env:HUB2_TEST_ROOT
New-ProtectedDirectory (Join-Path $T 'stage')
New-ProtectedDirectory (Join-Path $T 'tmp\release-x')
[IO.File]::WriteAllBytes((Join-Path $T 'tmp\release-x\hub.pyz'), [byte[]](80, 75, 5, 6))
New-Item -ItemType Directory -Path (Join-Path $T 'plain') | Out-Null
[IO.File]::WriteAllBytes((Join-Path $T 'plain\hub.pyz'), [byte[]](80, 75, 5, 6))
$refused = $false
try { New-ProtectedDirectory (Join-Path $T 'plain') } catch { $refused = $true }
Move-Item -LiteralPath (Join-Path $T 'stage') -Destination (Join-Path $T 'venv')
@{ root = (Test-ProtectedDirectory $T); plain = (Test-ProtectedDirectory (Join-Path $T 'plain'));
   venv = (Test-ProtectedDirectory (Join-Path $T 'venv')); refused_existing = $refused } | ConvertTo-Json -Compress
"""
                env = {**os.environ, 'HUB2_TEST_INSTALLER': str(self.SCRIPT), 'HUB2_TEST_ROOT': str(root)}
                encoded = __import__('base64').b64encode(body.encode('utf-16-le')).decode()
                result = subprocess.run([engine, '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                                        env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]),
                                 {'root': False, 'plain': False, 'venv': True, 'refused_existing': True})
                # The exact pinned roles: a real venv launcher and pyvenv.cfg
                # created inside the renamed protected directory, plus a
                # retained release input in protected staging.
                subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(root / 'venv')],
                               check=True, capture_output=True, timeout=300)
                subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(root / 'plain' / 'venv')],
                               check=True, capture_output=True, timeout=300)
                trusted = [root / 'venv' / 'Scripts' / 'python.exe', root / 'venv' / 'pyvenv.cfg',
                           root / 'tmp' / 'release-x' / 'hub.pyz']
                inherited = [root / 'plain' / 'venv' / 'Scripts' / 'python.exe',
                             root / 'plain' / 'venv' / 'pyvenv.cfg', root / 'plain' / 'hub.pyz']
                for path in trusted:
                    pinned = release.PinnedFile(str(path), 64 * 1024 * 1024, False)
                    pinned.close()
                for path in inherited:
                    with self.assertRaises(release.Refused) as refused:
                        release.PinnedFile(str(path), 64 * 1024 * 1024, False).close()
                    self.assertEqual(str(refused.exception), 'code_writer')


class PrivateFileTests(unittest.TestCase):
    def test_windows_acl_is_applied_once_to_each_requested_target(self):
        sid = "S-1-5-21-1-2-3-1001"
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / ".local"
            checkout = local / "hub-worktrees" / "existing"
            checkout.mkdir(parents=True)
            (checkout / "existing.txt").touch()
            private = local / "private.json"
            private.touch()

            advapi, kernel = Mock(), Mock()
            with (patch.object(client, "os", SimpleNamespace(name="nt")),
                  patch.object(client.ctypes, "WinDLL", create=True,
                                    side_effect=[advapi, kernel, advapi, kernel]),
                  patch.object(client.subprocess, "check_output",
                                    return_value=f'"test\\worker","{sid}"\n') as whoami):
                client.private_file(local)
                client.private_file(private)

            self.assertEqual(whoami.call_args_list, [
                call(["whoami", "/user", "/fo", "csv", "/nh"], text=True, timeout=10),
            ] * 2)
            self.assertEqual([call.args[0] for call in
                              advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.call_args_list],
                             [f"D:P(A;OICI;FA;;;{sid})", f"D:P(A;;FA;;;{sid})"])
            self.assertEqual([call.args[:2] for call in advapi.SetFileSecurityW.call_args_list],
                             [(str(local), 4), (str(private), 4)])

    @unittest.skipUnless(os.name == "nt", "requires Windows filesystem ACLs")
    def test_populated_directory_preserves_existing_acls_and_protects_new_files(self):
        def security(path):
            output = subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$ErrorActionPreference = 'Stop'; "
                 "$path = $env:HUB_TEST_ACL_TARGET; "
                 "$acl = if ([IO.Directory]::Exists($path)) { [IO.Directory]::GetAccessControl($path) } "
                 "else { [IO.File]::GetAccessControl($path) }; "
                 "$acl.GetSecurityDescriptorSddlForm('Access'); "
                 "$acl.GetAccessRules($true, $true, "
                 "[System.Security.Principal.SecurityIdentifier]) | "
                 "ForEach-Object { $_.IdentityReference.Value }"],
                env={**os.environ, "HUB_TEST_ACL_TARGET": str(path)}, text=True, timeout=20)
            return output.splitlines()

        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / ".local"
            local.mkdir()
            everyone = "S-1-1-0"
            subprocess.run(["icacls", str(local), "/grant", f"*{everyone}:(OI)(CI)R"],
                           check=True, capture_output=True, timeout=10)
            checkout = local / "hub-worktrees" / "existing"
            checkout.mkdir(parents=True)
            existing = checkout / "existing.txt"
            existing.write_text("existing", encoding="utf-8")
            descendants = list(local.rglob("*"))
            before = {path: security(path) for path in descendants}
            self.assertIn(everyone, before[existing][1:])

            client.private_file(local)

            self.assertEqual({path: security(path) for path in descendants}, before)
            identity = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"],
                                               text=True, timeout=10)
            _, sid = next(csv.reader(identity.strip().splitlines()))
            directory_acl, *directory_sids = security(local)
            self.assertTrue(directory_acl.startswith("D:P"), directory_acl)
            self.assertEqual(directory_sids, [sid])
            new_file = local / "new.txt"
            new_file.write_text("private", encoding="utf-8")
            self.assertEqual(security(new_file)[1:], [sid])

            client.private_file(existing)
            file_acl, *file_sids = security(existing)
            self.assertTrue(file_acl.startswith("D:P"), file_acl)
            self.assertEqual(file_sids, [sid])


if __name__ == '__main__':
    unittest.main()
