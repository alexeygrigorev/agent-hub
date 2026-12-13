import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_hub_host.agent import HOST_FAILURE_DETAILS, Bridge, closed_host_failure
from agent_hub_host.repository_clone import (REPOSITORY_CLONE_CAPABILITY, clone_repository,
                                             validate_clone_url)
from agent_hub_host.repository_identity import REPOSITORY_IDENTITY_CAPABILITY, qualified_workspace, read_git_origin

URL = 'https://github.com/Owner/Project'
TOKEN = qualified_workspace(URL)


def fake_clone(origin=URL, returncode=0, calls=None):
    """Runner seam: materialize a checkout whose origin is `origin`, like `git clone`."""
    def run(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        if returncode == 0:
            target = Path(argv[-1])
            subprocess.run(['git', 'init', '--quiet', str(target)], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(target), 'remote', 'add', 'origin', origin],
                           check=True, capture_output=True)
        return subprocess.CompletedProcess(argv, returncode, '', 'fatal: secret remote detail')
    return run


class RepositoryCloneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'root'
        self.root.mkdir()

    def bridge(self, runner):
        bridge = Bridge(Mock(), None, [self.root], ['codex'], executable=sys.executable,
                        launcher_config={'private_provider_homes': True})
        bridge.launcher.capabilities = lambda: {'codex': {'headless', 'interactive', 'effort'}}
        bridge.repository_clone_runner = runner
        return bridge

    def test_clone_url_validation_is_strict_and_bound_to_the_token(self):
        self.assertEqual(validate_clone_url(URL, TOKEN), 'github.com/owner/project')
        self.assertEqual(validate_clone_url(URL + '.git', TOKEN), 'github.com/owner/project')
        for url in ['http://github.com/Owner/Project', 'git@github.com:Owner/Project.git',
                    'https://user:token@github.com/Owner/Project', 'https://github.com:443/Owner/Project',
                    'https://github.com/Owner/Project?x=1', 'https://github.com/Owner/Project/extra',
                    'https://example.com/Owner/Project', 'file:///srv/Owner/Project', '--upload-pack=x',
                    'https://github.com/Owner/-Project', 'https://github.com/Owner/Other', None, 7]:
            with self.assertRaisesRegex(ValueError, '^repository_clone_url_invalid$'):
                validate_clone_url(url, TOKEN)

    def test_missing_checkout_is_cloned_under_first_root_then_resolved(self):
        calls = []
        bridge = self.bridge(fake_clone(calls=calls))
        workspace = bridge.resolve_workspace(TOKEN, clone_url=URL)
        self.assertEqual(workspace, self.root / 'project')
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], ['git', 'clone', '--quiet', '--'])
        self.assertEqual(argv[4], URL)
        self.assertNotIn('shell', kwargs)
        self.assertEqual(kwargs['env']['GIT_TERMINAL_PROMPT'], '0')
        self.assertIsNotNone(kwargs['timeout'])
        self.assertIn('workspace:' + TOKEN, bridge.advertisement.tags())
        self.assertFalse((self.root / '.hub-repo-clones').exists())
        # A later launch finds the checkout and never clones again.
        self.assertEqual(bridge.resolve_workspace(TOKEN, clone_url=URL), workspace)
        self.assertEqual(len(calls), 1)

    def test_without_clone_url_the_missing_checkout_still_fails_closed(self):
        calls = []
        bridge = self.bridge(fake_clone(calls=calls))
        with self.assertRaisesRegex(ValueError, 'workspace_identity_unavailable'):
            bridge.resolve_workspace(TOKEN)
        self.assertEqual(calls, [])

    def test_existing_unrelated_target_is_a_typed_conflict_and_untouched(self):
        other = self.root / 'project'
        (other / '.git').mkdir(parents=True)
        (other / '.git' / 'config').write_text('[remote "origin"]\n\turl = https://github.com/else/project\n', encoding='utf-8')
        (other / 'keep.txt').write_text('mine', encoding='utf-8')
        calls = []
        bridge = self.bridge(fake_clone(calls=calls))
        with self.assertRaises(ValueError) as caught:
            bridge.resolve_workspace(TOKEN, clone_url=URL)
        self.assertEqual(caught.exception.args, ('repository_clone_target_conflict',))
        self.assertEqual(calls, [])
        self.assertEqual((other / 'keep.txt').read_text(encoding='utf-8'), 'mine')
        reason, _detail = closed_host_failure(caught.exception)
        self.assertEqual(reason, 'repository_clone_target_conflict')

    def test_clone_failure_is_typed_and_leaves_no_partial_checkout(self):
        bridge = self.bridge(fake_clone(returncode=128))
        with self.assertRaises(ValueError) as caught:
            bridge.resolve_workspace(TOKEN, clone_url=URL)
        reason, detail = closed_host_failure(caught.exception)
        self.assertEqual(reason, 'repository_clone_failed')
        self.assertEqual(detail, HOST_FAILURE_DETAILS['repository_clone_failed'] + ' (exit_code=128)')
        self.assertNotIn('secret', detail)
        self.assertEqual(sorted(self.root.iterdir()), [])

        def timeout(argv, **kwargs):
            Path(argv[-1], '.git').mkdir(parents=True)  # partial clone killed at the deadline
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
        with self.assertRaisesRegex(ValueError, '^repository_clone_failed reason=timeout$'):
            self.bridge(timeout).resolve_workspace(TOKEN, clone_url=URL)
        self.assertEqual(sorted(self.root.iterdir()), [])

        with self.assertRaisesRegex(ValueError, '^repository_clone_failed reason=origin_mismatch$'):
            self.bridge(fake_clone(origin='https://github.com/else/project')).resolve_workspace(TOKEN, clone_url=URL)
        self.assertEqual(sorted(self.root.iterdir()), [])

    def test_concurrent_clones_of_one_token_are_serialized(self):
        calls = []
        slow = fake_clone(calls=calls)

        def runner(argv, **kwargs):
            time.sleep(0.05)
            return slow(argv, **kwargs)
        results, errors = [], []

        def worker():
            try:
                results.append(clone_repository([self.root], TOKEN, URL, runner=runner))
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(results), {self.root / 'project'})

    @unittest.skipUnless(shutil.which('git'), 'git unavailable')
    def test_real_git_clone_keeps_registry_origin(self):
        source = Path(self.temp.name).resolve() / 'source'
        env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'HOME': self.temp.name}
        subprocess.run(['git', 'init', '--quiet', '--bare', str(source)], check=True, env=env)
        seed = Path(self.temp.name).resolve() / 'seed'
        subprocess.run(['git', 'init', '--quiet', str(seed)], check=True, env=env)
        (seed / 'README').write_text('hello\n', encoding='utf-8')
        git = ['git', '-C', str(seed), '-c', 'user.name=t', '-c', 'user.email=t@example.test']
        subprocess.run([*git, 'add', 'README'], check=True, env=env)
        subprocess.run([*git, 'commit', '--quiet', '-m', 'seed'], check=True, env=env)
        subprocess.run([*git, 'push', '--quiet', str(source), 'HEAD:refs/heads/main'], check=True, env=env)
        subprocess.run(['git', '-C', str(source), 'symbolic-ref', 'HEAD', 'refs/heads/main'], check=True, env=env)
        # Redirect the HTTPS origin to the local bare repository without any
        # validator seam: the stored remote stays the registry URL.
        redirect = {**env, 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.{source}.insteadOf',
                    'GIT_CONFIG_VALUE_0': URL}
        with patch.dict(os.environ, redirect, clear=True):
            bridge = self.bridge(subprocess.run)
            workspace = bridge.resolve_workspace(TOKEN, clone_url=URL)
        self.assertEqual(workspace, self.root / 'project')
        self.assertEqual((workspace / 'README').read_text(encoding='utf-8'), 'hello\n')
        self.assertEqual(read_git_origin(workspace, [self.root]), 'github.com/owner/project')

    def test_heartbeat_advertises_clone_capability_with_repository_identity(self):
        bridge = self.bridge(fake_clone())
        bridge.heartbeat([], include_native_sessions=False)
        tags = bridge.client.heartbeat.call_args.args[2]
        self.assertIn(REPOSITORY_IDENTITY_CAPABILITY, tags)
        self.assertIn(REPOSITORY_CLONE_CAPABILITY, tags)


if __name__ == '__main__':
    unittest.main()
