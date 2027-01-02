import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent_hub_host.implement_workspace import prepare_workspace


class ImplementWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = self.root / 'origin.git'
        self.seed = self.root / 'seed'
        self.shared = self.root / 'shared'
        self.git(self.root, 'init', '--bare', str(self.origin))
        self.git(self.root, 'init', '-b', 'main', str(self.seed))
        self.git(self.seed, 'config', 'user.email', 'test@example.test')
        self.git(self.seed, 'config', 'user.name', 'test')
        (self.seed / 'tracked').write_text('main')
        self.git(self.seed, 'add', 'tracked')
        self.git(self.seed, 'commit', '-m', 'main')
        self.git(self.seed, 'remote', 'add', 'origin', str(self.origin))
        self.git(self.seed, 'push', 'origin', 'main')
        self.git(self.root, 'clone', '-b', 'main', str(self.origin), str(self.shared))
        self.git(self.shared, 'switch', '-c', 'old-merged-feature')

    def git(self, root, *args):
        return subprocess.run(['git', '-C', str(root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_new_intakes_use_fresh_main_and_continuation_keeps_dirty_work(self):
        # Advance origin after the shared checkout was cloned.
        (self.seed / 'tracked').write_text('fresh-main')
        self.git(self.seed, 'commit', '-am', 'advance origin')
        self.git(self.seed, 'push', 'origin', 'main')
        expected = self.git(self.seed, 'rev-parse', 'HEAD')
        first = prepare_workspace(self.shared, 'implement', 'intake-1', 'org/repo')
        self.assertEqual(self.git(first, 'rev-parse', 'HEAD'), expected)
        self.assertEqual(self.git(self.shared, 'branch', '--show-current'), 'old-merged-feature')
        (first / 'tracked').write_text('work in progress')
        with patch('agent_hub_host.implement_workspace.subprocess.run', wraps=subprocess.run) as run:
            self.assertEqual(prepare_workspace(self.shared, None, 'intake-1', 'org/repo'), first)
            self.assertEqual(prepare_workspace(first, 'implement', 'intake-1', 'org/repo'), first)
            self.assertFalse(any('fetch' in call.args[0] for call in run.call_args_list))
        self.assertEqual((first / 'tracked').read_text(), 'work in progress')
        second = prepare_workspace(self.shared, 'implement', 'intake-2', 'org/repo')
        self.assertNotEqual(first, second)
        self.assertEqual(self.git(second, 'rev-parse', 'HEAD'), expected)
        with self.assertRaisesRegex(ValueError, 'owner_conflict'):
            prepare_workspace(first, 'implement', 'foreign-intake', 'org/repo')

    def test_label_launch_ack_and_bound_continuation_use_intake_worktree(self):
        from test_host import HostTests
        fixture = HostTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        checkout = fixture.root / 'relay'
        self.git(fixture.root, 'clone', '-b', 'main', str(self.origin), str(checkout))
        offer = fixture.offer()
        offer['launch'].update(workspace='relay', purpose='implement')
        acknowledgements = []
        fixture.bridge.offer(offer, lambda *args: acknowledgements.append(args))
        resolved = Path(fixture.native.process['workspace'])
        self.assertNotEqual(resolved, checkout)
        self.assertEqual(acknowledgements[0][2]['resolved_workspace'], str(resolved))
        self.assertEqual(self.git(resolved, 'rev-parse', 'HEAD'), self.git(self.seed, 'rev-parse', 'HEAD'))
        continuation = fixture.offer(operation_id='continuation', session_id='continuation')
        continuation['launch'].update(workspace=str(resolved), purpose='implement')
        self.assertEqual(fixture.bridge.validate_launch(continuation)['workspace'], str(resolved))
        # Old offers remain reconcilable after the isolation rollout.
        offer['launch']['purpose'] = 'implement'
        fixture.bridge.offer(offer)

    def test_orchestrate_runs_in_place_without_intake_worktree(self):
        # Intake 6b3b340c (operation 35e2b548:0): a parent-authorized
        # --purpose orchestrate launch was rejected on Windows as
        # invalid_session_purpose although the CLI offers orchestrate.
        # Orchestrators fan out child workers and must not occupy the intake
        # branch worktree: they run in place like review/think.
        wt = prepare_workspace(self.shared, 'orchestrate', 'intake-orch', 'org/repo')
        self.assertEqual(wt, self.shared.resolve())
        self.assertFalse((self.shared / '.local' / 'hub-worktrees').exists())
        with self.assertRaisesRegex(ValueError, '^invalid_session_purpose$'):
            prepare_workspace(self.shared, 'bogus-purpose', 'intake-orch', 'org/repo')

    def test_concurrent_same_intake_reuses_and_different_intakes_isolate(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            paths = list(pool.map(lambda intake: prepare_workspace(self.shared, 'implement', intake, 'org/repo'), ['one', 'two', 'one']))
        self.assertEqual(paths[0], paths[2])
        self.assertNotEqual(paths[0], paths[1])

    def test_workspace_git_ignores_inherited_repository_context(self):
        expected = self.git(self.seed, 'rev-parse', 'HEAD')
        inherited = {
            'GIT_DIR': str(self.seed / '.git'),
            'GIT_WORK_TREE': str(self.seed),
            'GIT_INDEX_FILE': str(self.seed / '.git' / 'index'),
            'GIT_COMMON_DIR': str(self.seed / '.git'),
        }
        with patch.dict(os.environ, inherited):
            self.assertEqual(self.git(self.shared, 'rev-parse', '--is-inside-work-tree'), 'false')
            named = prepare_workspace(self.shared, 'implement', 'intake-env', 'org/repo')
            self.assertEqual(prepare_workspace(named, 'fix', 'intake-env', 'org/repo'), named)
            detached = prepare_workspace(self.shared, 'implement', 'intake-env', 'org/repo',
                                         intake_worktree='detached', launch_key='session-env')
            self.assertEqual({name: os.environ[name] for name in inherited}, inherited)

        for worktree in (named, detached):
            with self.subTest(worktree=worktree.name):
                self.assertEqual(worktree.parent, self.shared.resolve() / '.local' / 'hub-worktrees')
                self.assertEqual(self.git(worktree, 'rev-parse', 'HEAD'), expected)
                self.assertEqual(self.git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir'),
                                 self.git(self.shared, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
        self.assertEqual(self.git(self.seed, 'worktree', 'list', '--porcelain').count('worktree '), 1)

    def test_bare_repository_roots_can_prepare_linked_worktrees(self):
        mirror = self.root / 'mirror.git'
        self.git(self.root, 'clone', '--bare', str(self.seed), str(mirror))
        # The incident checkout kept its .git directory and tracked files but
        # had core.bare=true in the shared repository config.
        self.git(self.shared, 'config', 'core.bare', 'true')
        expected = self.git(self.seed, 'rev-parse', 'HEAD')
        for root in (self.shared, mirror):
            with self.subTest(root=root.name):
                self.assertEqual(self.git(root, 'rev-parse', '--is-inside-work-tree'), 'false')
                named = prepare_workspace(root, 'implement', 'intake-bare', 'org/repo')
                self.assertEqual(prepare_workspace(root, 'fix', 'intake-bare', 'org/repo'), named)
                detached = prepare_workspace(root, 'implement', 'intake-bare', 'org/repo',
                                             intake_worktree='detached', launch_key='session-bare')
                for worktree in (named, detached):
                    self.assertEqual(worktree.parent, root.resolve() / '.local' / 'hub-worktrees')
                    self.assertEqual(self.git(worktree, 'rev-parse', '--is-inside-work-tree'), 'true')
                    self.assertEqual(self.git(worktree, 'rev-parse', 'HEAD'), expected)
                self.assertEqual(self.git(root, 'config', 'core.bare'), 'true')

    def test_git_admin_directory_is_not_a_workspace(self):
        for bare in ('false', 'true'):
            with self.subTest(bare=bare):
                self.git(self.shared, 'config', 'core.bare', bare)
                with self.assertRaisesRegex(ValueError, 'operation=rev-parse reason=not_work_tree$'):
                    prepare_workspace(self.shared / '.git', 'implement', 'intake-admin', 'org/repo')

    def test_read_purposes_need_no_git_and_failed_fetch_does_not_launch_shared(self):
        directory = self.root / 'non-git'
        directory.mkdir()
        for purpose in ('review', 'think', 'orchestrate'):
            self.assertEqual(prepare_workspace(directory, purpose, None, None), directory)
        self.git(self.shared, 'remote', 'set-url', 'origin', str(self.root / 'missing'))
        with self.assertRaisesRegex(ValueError, 'git_failed'):
            prepare_workspace(self.shared, 'implement', 'one', 'org/repo')
        self.assertEqual(self.git(self.shared, 'branch', '--show-current'), 'old-merged-feature')

    def test_plain_non_git_workspace_runs_in_place_for_implement(self):
        # Desktop `home` workspace (DESKTOP-FP4OP26, intake 2699b8d7): the user
        # profile is not a repository, so interactive starts must run in place
        # instead of failing `git rev-parse` with exit 128.
        directory = self.root / 'plain-home'
        directory.mkdir()
        with patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': str(self.root)}):
            for purpose in (None, 'implement', 'fix'):
                self.assertEqual(prepare_workspace(directory, purpose, 'intake-home', 'org/home'), directory.resolve())
        self.assertFalse((directory / '.local').exists())

    def test_dangling_gitfile_husk_is_not_a_plain_directory(self):
        # Review of PR 728: a retired worktree husk whose gitfile points at a
        # pruned admin dir prints "not a git repository: <admin>" (exit 128);
        # it must refuse loudly instead of running in place.
        husk = self.shared / '.local' / 'hub-worktrees' / ('a' * 64)
        husk.mkdir(parents=True)
        (husk / '.git').write_text('gitdir: ' + str(self.shared / '.git' / 'worktrees' / 'gone') + '\n')
        with self.assertRaisesRegex(ValueError, '^implement_worktree_git_failed operation=rev-parse exit_code=128$'):
            prepare_workspace(husk, 'implement', 'intake-husk', 'org/repo')
        loose = self.root / 'loose'
        loose.mkdir()
        (loose / '.git').write_text('gitdir: ' + str(self.root / 'missing-admin') + '\n')
        with patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': str(self.root)}):
            with self.assertRaisesRegex(ValueError, 'implement_worktree_git_failed'):
                prepare_workspace(loose, 'implement', 'intake-loose', 'org/repo')
        plain = self.root / 'plain-under-env'
        plain.mkdir()
        with patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': str(self.root), 'GIT_WORK_TREE': str(plain)}):
            with self.assertRaisesRegex(ValueError, 'implement_worktree_git_failed'):
                prepare_workspace(plain, 'implement', 'intake-env', 'org/repo')

    def test_git_failure_other_than_not_a_repository_stays_loud(self):
        directory = self.root / 'odd'
        directory.mkdir()
        failed = subprocess.CompletedProcess([], 128, '', 'fatal: detected dubious ownership in repository')
        with patch('agent_hub_host.implement_workspace.subprocess.run', return_value=failed):
            with self.assertRaisesRegex(ValueError, '^implement_worktree_git_failed operation=rev-parse exit_code=128$'):
                prepare_workspace(directory, 'implement', 'intake-odd', 'org/odd')

    def test_foreign_path_and_symlink_refused(self):
        directory = self.shared / '.local' / 'hub-worktrees'
        directory.parent.mkdir()
        if os.name != 'nt':
            directory.symlink_to(self.root, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'path_untrusted'):
                prepare_workspace(self.shared, 'implement', 'one', 'org/repo')

    def test_default_branch_master_when_origin_has_no_main(self):
        origin = self.root / 'origin-master.git'
        seed = self.root / 'seed-master'
        checkout = self.root / 'checkout-master'
        self.git(self.root, 'init', '--bare', str(origin))
        self.git(self.root, 'init', '-b', 'master', str(seed))
        self.git(seed, 'config', 'user.email', 'test@example.test')
        self.git(seed, 'config', 'user.name', 'test')
        (seed / 'tracked').write_text('master')
        self.git(seed, 'add', 'tracked')
        self.git(seed, 'commit', '-m', 'master')
        self.git(seed, 'remote', 'add', 'origin', str(origin))
        self.git(seed, 'push', 'origin', 'master')
        self.git(origin, 'symbolic-ref', 'HEAD', 'refs/heads/master')
        self.git(self.root, 'clone', '-b', 'master', str(origin), str(checkout))
        expected = self.git(seed, 'rev-parse', 'HEAD')
        wt = prepare_workspace(checkout, 'implement', 'intake-master', 'org/repo-master')
        self.assertEqual(self.git(wt, 'rev-parse', 'HEAD'), expected)
        self.assertEqual((wt / 'tracked').read_text(), 'master')

    def test_detached_start_creates_fresh_worktree_from_origin_main(self):
        (self.seed / 'tracked').write_text('fresh-main')
        self.git(self.seed, 'commit', '-am', 'advance origin')
        self.git(self.seed, 'push', 'origin', 'main')
        expected = self.git(self.seed, 'rev-parse', 'HEAD')
        wt = prepare_workspace(self.shared, 'implement', 'intake-detached', 'org/repo',
                               intake_worktree='detached', launch_key='session-a')
        self.assertNotEqual(wt, self.shared.resolve())
        self.assertEqual(self.git(wt, 'rev-parse', 'HEAD'), expected)
        self.assertEqual(self.git(wt, 'branch', '--show-current'), '')
        self.assertEqual(self.git(self.shared, 'branch', '--show-current'), 'old-merged-feature')
        # Replay of the same launch reuses its own worktree; another launch gets a new one.
        self.assertEqual(prepare_workspace(self.shared, 'implement', 'intake-detached', 'org/repo',
                                           intake_worktree='detached', launch_key='session-a'), wt)
        other = prepare_workspace(wt, 'implement', 'intake-detached', 'org/repo',
                                  intake_worktree='detached', launch_key='session-b')
        self.assertNotIn(other, {wt, self.shared.resolve()})
        self.assertEqual(other.parent, self.shared.resolve() / '.local' / 'hub-worktrees')
        self.assertEqual(self.git(other, 'rev-parse', 'HEAD'), expected)
        # Non-detached implement from a detached worktree also unwraps to the parent checkout (never nests).
        named = prepare_workspace(wt, 'implement', 'intake-detached', 'org/repo')
        self.assertEqual(named.parent, self.shared.resolve() / '.local' / 'hub-worktrees')
        self.assertFalse((wt / '.local' / 'hub-worktrees').exists())

    def test_detached_continuation_from_existing_worktree_never_adds_on_existing_path(self):
        # Intake f735c486: a continuation given a predecessor detached worktree
        # path must adopt or allocate new, never fail with
        # implement_worktree_git_failed / git exit 128 "already exists".
        import shutil
        (self.seed / 'tracked').write_text('fresh-main')
        self.git(self.seed, 'commit', '-am', 'advance origin')
        self.git(self.seed, 'push', 'origin', 'main')
        wt_old = prepare_workspace(self.shared, 'implement', 'intake-detached', 'org/repo',
                                   intake_worktree='detached', launch_key='session-old')
        # Existing detached path as requested: allocate a new path, no git 128.
        wt_new = prepare_workspace(wt_old, 'implement', 'intake-detached', 'org/repo',
                                   intake_worktree='detached', launch_key='session-new')
        self.assertNotEqual(wt_new, wt_old.resolve())
        self.assertTrue(wt_new.is_dir())
        # Retired (prunable) own target: replay prunes and recreates.
        shutil.rmtree(wt_old)
        wt_re = prepare_workspace(self.shared, 'implement', 'intake-detached', 'org/repo',
                                 intake_worktree='detached', launch_key='session-old')
        self.assertTrue(wt_re.is_dir())
        self.assertEqual(wt_re, wt_old.resolve() if wt_old.exists() else wt_re)
        # Missing requested worktree path unwraps to the parent checkout.
        shutil.rmtree(wt_re, ignore_errors=True)
        wt_missing = prepare_workspace(wt_re, 'implement', 'intake-detached', 'org/repo',
                                       intake_worktree='detached', launch_key='session-missing')
        self.assertTrue(wt_missing.is_dir())
        self.assertEqual(wt_missing.parent, self.shared.resolve() / '.local' / 'hub-worktrees')
        # Colliding per-launch target with foreign files allocates new.
        import hashlib
        digest = hashlib.sha256(b'session-collide').hexdigest()[:24]
        colliding = self.shared.resolve() / '.local' / 'hub-worktrees' / ('detached-' + digest)
        colliding.parent.mkdir(parents=True, exist_ok=True)
        colliding.mkdir(exist_ok=True)
        (colliding / 'foreign').write_text('keep')
        wt_alloc = prepare_workspace(self.shared, 'implement', 'intake-detached', 'org/repo',
                                    intake_worktree='detached', launch_key='session-collide')
        self.assertNotEqual(wt_alloc, colliding.resolve())
        self.assertTrue((colliding / 'foreign').is_file())

    def test_exact_cwd_runs_in_that_directory_without_nested_worktree(self):
        wt = prepare_workspace(self.shared, 'implement', 'intake-cwd', 'org/repo', exact_cwd=True)
        self.assertEqual(wt, self.shared.resolve())
        self.assertFalse((self.shared / '.local' / 'hub-worktrees').exists())

    def test_hub_scratch_plain_directory_ignores_detached_worktree(self):
        scratch_dir = self.root / 'plain-scratch'
        scratch_dir.mkdir()
        wt = prepare_workspace(scratch_dir, 'implement', '0a032b32', 'hub/scratch',
                               intake_worktree='detached', launch_key='050770d3')
        self.assertEqual(wt, scratch_dir.resolve())

    def test_non_scratch_plain_directory_refuses_detached_worktree(self):
        plain_dir = self.root / 'plain-non-git'
        plain_dir.mkdir()
        with self.assertRaisesRegex(ValueError, '^detached_worktree_requires_git_repository$'):
            prepare_workspace(plain_dir, 'implement', 'intake-plain', 'org/repo',
                              intake_worktree='detached', launch_key='session-plain')

    def test_no_branch_bots_management_uses_detached_worktree_without_hub_intake_branch(self):
        wt = prepare_workspace(self.shared, 'implement', 'intake-bots-1', 'alexeygrigorev/bots-management',
                               launch_key='session-bots-1')
        self.assertTrue(wt.is_dir())
        self.assertIn('detached-', wt.name)
        sym = subprocess.run(['git', '-C', str(wt), 'symbolic-ref', '-q', 'HEAD'],
                             capture_output=True, text=True, check=False)
        self.assertNotEqual(sym.returncode, 0, 'HEAD must be detached, never a named branch')
        branches = subprocess.run(['git', '-C', str(self.shared), 'for-each-ref', '--format=%(refname)', 'refs/heads/hub/'],
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(branches, '')

    def test_configured_no_branch_project_uses_detached_worktree(self):
        wt = prepare_workspace(self.shared, 'fix', 'intake-cfg-1', 'org/direct-only',
                               launch_key='session-cfg-1',
                               no_branch_projects=[{'project': 'org/direct-only', 'aliases': []}])
        self.assertIn('detached-', wt.name)
        sym = subprocess.run(['git', '-C', str(wt), 'symbolic-ref', '-q', 'HEAD'],
                             capture_output=True, text=True, check=False)
        self.assertNotEqual(sym.returncode, 0)
        branches = subprocess.run(['git', '-C', str(self.shared), 'for-each-ref', '--format=%(refname)', 'refs/heads/hub/'],
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(branches, '')


if __name__ == '__main__':
    unittest.main()
