"""Tests for agent_hub_host.disk_hygiene (AC1 & AC5)."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub_host import disk_hygiene


def _init_git_worktree(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=path, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=path, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=path, check=True)
    (path / 'tracked.py').write_text('print(1)\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'tracked.py'], cwd=path, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=path, check=True)


class DiskHygieneTests(unittest.TestCase):
    def test_rotation_gap_protects_standing_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deny = disk_hygiene.default_denylist(home)
            for role in ('oncall', 'orchestrator'):
                root = home / 'git' / f'agent-hub-wt-{role}-run'
                (root / 'ops' / role).mkdir(parents=True)
                self.assertIn(root, disk_hygiene.discover_worktrees(home))
                self.assertTrue(disk_hygiene.is_denylisted(root, deny))
                self.assertTrue(disk_hygiene.is_denylisted(root / 'ops' / role, deny))
                self.assertFalse(disk_hygiene.is_denylisted(root.with_name(root.name + '-old'), deny))

    def test_docker_apply_uses_reported_reclaim_after_age_filter(self):
        def result(stdout):
            return subprocess.CompletedProcess([], 0, stdout=stdout)

        with (
            mock.patch.object(disk_hygiene.shutil, 'which', return_value='/usr/bin/docker'),
            mock.patch.object(disk_hygiene.subprocess, 'run', side_effect=[
                result(''), result('Images|15.1GB\nBuild Cache|1GB\n'),
                result('Total reclaimed space: 0B\n'), result('ID RECLAIMABLE SIZE\n\nTotal:\t32kB\n'),
            ]) as docker,
        ):
            images, build = disk_hygiene.plan_and_clean_docker(apply=True)
        self.assertEqual((images['status'], images['bytes']), ('NO_CHANGE', 0))
        self.assertEqual((build['status'], build['bytes']), ('REMOVED', 32_000))
        self.assertEqual(
            [call.args[0] for call in docker.call_args_list[-2:]],
            [
                ['docker', 'image', 'prune', '-a', '-f', '--filter', 'until=24h'],
                ['docker', 'builder', 'prune', '-f', '--filter', 'until=24h'],
            ],
        )

    def test_docker_dry_run_reports_estimate_without_pruning(self):
        with (
            mock.patch.object(disk_hygiene.shutil, 'which', return_value='/usr/bin/docker'),
            mock.patch.object(disk_hygiene.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, stdout=''),
                subprocess.CompletedProcess([], 0, stdout='Images|15.1GB\n'),
            ]) as docker,
        ):
            [images] = disk_hygiene.plan_and_clean_docker(apply=False)
        self.assertEqual((images['status'], images['bytes']), ('WOULD_REMOVE', 15_100_000_000))
        self.assertEqual(docker.call_count, 2)

    def test_docker_apply_keeps_unavailable_reclaim_unknown(self):
        with (
            mock.patch.object(disk_hygiene.shutil, 'which', return_value='/usr/bin/docker'),
            mock.patch.object(disk_hygiene.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, stdout=''),
                subprocess.CompletedProcess([], 0, stdout='Images|15.1GB\n'),
                subprocess.CompletedProcess([], 0, stdout='Total reclaimed space: unknown\n'),
            ]),
        ):
            [images] = disk_hygiene.plan_and_clean_docker(apply=True)
        self.assertEqual((images['status'], images['bytes']), ('RECLAIM_UNKNOWN', 0))

    def test_nested_hub_worktree_uses_finished_session_artifact_retention_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            checkout = home / 'work' / 'bundle' / 'checkout'
            _init_git_worktree(checkout)
            workspace = checkout / '.local' / 'hub-worktrees' / 'nested'
            subprocess.run(['git', 'worktree', 'add', '-q', '--detach', str(workspace)],
                           cwd=checkout, check=True)
            environment = workspace / '.venv'
            environment.mkdir()
            (environment / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
            now = time.time()
            finished = {'workspace': str(workspace), 'state': 'completed', 'updated_at': now - 90000}
            active = {**finished, 'state': 'running'}
            cases = (
                ([finished], set(), [str(environment)]),
                ([active], set(), []),
                (None, set(), []),
                ([finished], {workspace}, []),
            )
            for sessions, opened, expected in cases:
                with (
                    self.subTest(sessions=sessions, opened=opened),
                    mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=sessions),
                    mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(opened, True)),
                    mock.patch.object(disk_hygiene, 'is_worktree_safe_to_prune') as whole_tree_check,
                ):
                    result = disk_hygiene.run_hygiene(
                        home=home, mount_path=home, include_docker=False, now_s=now,
                    )
                    self.assertEqual([action['path'] for action in result['actions']], expected)
                    whole_tree_check.assert_not_called()

    def test_data_artifacts_require_dedicated_finished_native_tmpdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp).resolve()
            workspace = data / 'finished'
            _init_git_worktree(workspace)
            (workspace / '.gitignore').write_text('target/\n.local/\n', encoding='utf-8')
            target = workspace / 'target'
            target.mkdir()
            session = '3ab391e2-ff31-48ed-8e0c-eb0397eb29ec'
            tag = f'task-hub2-{session}'
            scratch = workspace / '.local' / 'tmp' / f'hub2-{session}'
            scratch.mkdir(parents=True)
            (scratch / 'build').mkdir()
            now = time.time() + 2 * 86400
            finished = {
                'id': 'native-id', 'tag': tag, 'workspace': str(workspace),
                'state': 'exited', 'worker_alive': False, 'containment_empty': True,
                'labels': {'hub.managed': 'true', 'hub.session': session},
                'updated_at_ms': int((now - 30 * 3600) * 1000),
            }
            paths = [path for _, _, path in disk_hygiene.data_artifacts(data, [finished], now)]
            self.assertEqual(paths, [scratch])
            active = {**finished, 'state': 'running'}
            self.assertEqual(list(disk_hygiene.data_artifacts(data, [finished, active], now)), [])
            payload = {'session': {'id': session, 'state': 'stopped', 'native_id': 'native-id',
                                   'workspace': str(workspace)}}
            with mock.patch.object(disk_hygiene.subprocess, 'run') as command:
                command.return_value.stdout = json.dumps(payload)
                self.assertTrue(disk_hygiene.hub_session_finished(finished, workspace))
                payload['session']['state'] = 'admitted'
                command.return_value.stdout = json.dumps(payload)
                self.assertFalse(disk_hygiene.hub_session_finished(finished, workspace))

    def test_data_artifact_tree_rejects_recovery_data_and_nested_mounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp).resolve()
            target = data / 'build'
            target.mkdir()
            now = time.time() + 2 * 86400
            device = data.stat().st_dev
            self.assertTrue(disk_hygiene.safe_artifact_tree(target, device, set(), now - 86400))
            self.assertFalse(disk_hygiene.safe_artifact_tree(target, device, {target / 'mount'}, now - 86400))
            for name in ('private.sqlite', 'PG_VERSION', 'recovery.dump.gz', 'pg_wal'):
                (target / name).touch()
                self.assertFalse(disk_hygiene.safe_artifact_tree(target, device, set(), now - 86400))
                (target / name).unlink()

    def test_retired_scratch_restores_existing_handles_and_blocks_new_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'session-tmp'
            path.mkdir()
            build_output = path / 'build-output'
            build_output.write_bytes(b'build evidence')
            device = path.stat().st_dev
            cutoff = time.time() + 60
            with build_output.open('rb') as previous:
                self.assertFalse(disk_hygiene.reclaim_data_artifact(path, device, set(), cutoff))
                self.assertEqual(previous.read(), build_output.read_bytes())

            def open_after_snapshot(paths):
                result = real_scan(paths)
                self.assertEqual(result, (set(), True))
                with self.assertRaises(FileNotFoundError):
                    build_output.open('rb')
                return result

            real_scan = disk_hygiene.scan_open_paths
            with mock.patch.object(disk_hygiene, 'scan_open_paths', side_effect=open_after_snapshot):
                self.assertTrue(disk_hygiene.reclaim_data_artifact(path, device, set(), cutoff))
            self.assertFalse(path.exists())

    def test_only_old_flat_dumps_with_matching_storagebox_bytes_are_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / 'staging'
            mirror = Path(tmp) / 'mirror'
            destination = mirror / 'pg-relay' / 'relay' / '2026' / '12' / '01'
            destination.mkdir(parents=True)
            stage.mkdir()
            source = stage / 'relay-pg-relay-20261201T0230+0100.dump.gz'
            source.write_bytes(b'local')
            copy = destination / source.name
            copy.write_bytes(b'wrong')
            now = time.time()
            self.assertEqual(list(disk_hygiene.mirrored_dumps(stage, mirror, now + 10 * 86400)), [])
            copy.write_bytes(b'local')
            self.assertEqual(list(disk_hygiene.mirrored_dumps(stage, mirror, now)), [])
            candidates = list(disk_hygiene.mirrored_dumps(stage, mirror, now + 10 * 86400))
            self.assertEqual([path for path, _ in candidates], [source])
            self.assertEqual(disk_hygiene.dump_signature(candidates[0][1]),
                             disk_hygiene.dump_signature(source.stat()))
            copy.unlink()
            retained, identity = disk_hygiene.retain_staged_dump(
                source, candidates[0][1], Path(tmp) / 'archive' / 'agent-hub-data-staging',
            )
            self.assertEqual(retained.read_bytes(), b'local')
            self.assertEqual(disk_hygiene.dump_signature(retained.stat()), identity)
            self.assertTrue(source.is_file())

    def test_dry_run_and_apply_clean_only_untracked_artifacts_on_idle_finished_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            wt = home / 'git' / 'demo-wt-123'
            _init_git_worktree(wt)
            # Rebuildable untracked artifacts
            (wt / '.venv' / 'lib').mkdir(parents=True)
            (wt / '.venv' / 'lib' / 'pkg.bin').write_bytes(b'x' * 4096)
            (wt / 'node_modules' / 'pkg').mkdir(parents=True)
            (wt / 'node_modules' / 'pkg' / 'index.js').write_bytes(b'y' * 2048)
            (wt / 'target' / 'debug').mkdir(parents=True)
            (wt / 'target' / 'debug' / 'app').write_bytes(b'z' * 8192)
            (wt / 'target' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n', encoding='utf-8')
            (wt / '__pycache__').mkdir()
            (wt / '__pycache__' / 'a.pyc').write_bytes(b'p' * 512)
            # Tracked build/ file must NEVER be deleted
            (wt / 'build').mkdir()
            (wt / 'build' / 'kept.txt').write_text('tracked\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'build/kept.txt'], cwd=wt, check=True)
            subprocess.run(['git', 'commit', '-q', '-m', 'track build'], cwd=wt, check=True)
            # Dirty tracked file must NEVER be deleted
            (wt / 'tracked.py').write_text('print(2)\n', encoding='utf-8')

            now = 1_800_000_000.0
            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({
                'items': [{
                    'id': 's1',
                    'state': 'completed',
                    'workspace': str(wt),
                    'updated_at': now - 30 * 3600,
                }],
                'next_cursor': None,
            }), encoding='utf-8')

            dry = disk_hygiene.run_hygiene(
                apply=False, home=home, sessions_json=sessions_file, now_s=now, mount_path=home, include_docker=False,
            )
            self.assertEqual(dry['mode'], 'dry-run')
            self.assertGreater(dry['total_bytes'], 0)
            self.assertTrue((wt / '.venv').exists())
            self.assertTrue((wt / 'target').exists())
            self.assertIn('DAILY_HYGIENE_SUMMARY', dry['daily_line'])

            applied = disk_hygiene.run_hygiene(
                apply=True, home=home, sessions_json=sessions_file, now_s=now, mount_path=home, include_docker=False,
            )
            self.assertEqual(applied['mode'], 'apply')
            self.assertFalse((wt / '.venv').exists())
            self.assertFalse((wt / 'node_modules').exists())
            self.assertFalse((wt / 'target').exists())
            self.assertFalse((wt / '__pycache__').exists())
            # Worktree, tracked build/, and dirty tracked.py are preserved
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / 'build' / 'kept.txt').exists())
            self.assertEqual((wt / 'tracked.py').read_text(encoding='utf-8'), 'print(2)\n')
            self.assertGreater(applied['categories_bytes']['venv'], 0)
            self.assertGreater(applied['categories_bytes']['rust_target'], 0)

    def _apply_to_idle_projects(self, home: Path) -> dict:
        """Run the project-directory pass with every file far past the idle limit."""
        with (
            mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=None),
            mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(set(), True)),
        ):
            return disk_hygiene.run_hygiene(
                apply=True, home=home, include_docker=False, now_s=time.time() + 10 * 86400, mount_path=home,
            )

    def test_keeps_tracked_paths_of_every_category_in_a_checkout_below_a_plain_directory(self):
        # Hub tasks use ~/work/<task>/website: the task directory itself is not a repository.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            checkout = home / 'work' / 'task' / 'website'
            _init_git_worktree(checkout)
            kept = []
            for name in disk_hygiene.ARTIFACT_CATEGORIES:
                directory = checkout / 'scripts' / name
                directory.mkdir(parents=True)
                (directory / 'kept.py').write_text('kept\n', encoding='utf-8')
                kept.append(directory / 'kept.py')
            (checkout / 'scripts' / 'Cargo.toml').write_text('[package]\n', encoding='utf-8')
            subprocess.run(['git', 'add', '-f', 'scripts'], cwd=checkout, check=True)
            untracked = checkout / 'node_modules'
            untracked.mkdir()
            (untracked / 'a.js').write_text('x', encoding='utf-8')
            result = self._apply_to_idle_projects(home)
            self.assertEqual([path for path in kept if not path.exists()], [])
            self.assertFalse(untracked.exists())
            self.assertIn(
                {'path': str(checkout / 'scripts' / 'target'), 'reason': 'git_tracked_or_unknown'}, result['skipped'],
            )

    def test_keeps_artifacts_when_git_cannot_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            # A linked worktree whose parent clone was removed.
            orphan = home / 'work' / 'orphan'
            (orphan / 'build').mkdir(parents=True)
            (orphan / 'build' / 'a.txt').write_text('x', encoding='utf-8')
            (orphan / '.git').write_text(f'gitdir: {home}/gone/.git/worktrees/orphan\n', encoding='utf-8')
            # An unusable .git must not make git answer for an outer repository.
            outer = home / 'work' / 'outer'
            _init_git_worktree(outer)
            broken = outer / 'nested'
            (broken / '.git').mkdir(parents=True)
            (broken / 'build').mkdir()
            (broken / 'build' / 'a.txt').write_text('x', encoding='utf-8')
            self._apply_to_idle_projects(home)
            self.assertTrue((orphan / 'build' / 'a.txt').exists())
            self.assertTrue((broken / 'build' / 'a.txt').exists())

            healthy = home / 'work' / 'healthy'
            _init_git_worktree(healthy)
            (healthy / 'build').mkdir()
            (healthy / 'build' / 'a.txt').write_text('x', encoding='utf-8')
            real_run = subprocess.run

            def git_times_out(command, *args, **kwargs):
                if command[0] == 'git':
                    raise subprocess.TimeoutExpired(command, 10)
                return real_run(command, *args, **kwargs)

            with mock.patch.object(disk_hygiene.subprocess, 'run', side_effect=git_times_out):
                self._apply_to_idle_projects(home)
            self.assertTrue((healthy / 'build' / 'a.txt').exists())
            self._apply_to_idle_projects(home)
            self.assertFalse((healthy / 'build').exists())

    def test_keeps_a_repository_inside_an_ignored_artifact_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / 'work' / 'project'
            _init_git_worktree(project)
            (project / '.gitignore').write_text('build/\n', encoding='utf-8')
            _init_git_worktree(project / 'build' / 'site')
            self._apply_to_idle_projects(home)
            self.assertTrue((project / 'build' / 'site' / 'tracked.py').exists())

    def test_target_is_rust_output_only_with_evidence_of_a_rust_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / 'work'
            for name in ('plain', 'cargo', 'tagged'):
                (work / name / 'target').mkdir(parents=True)
                (work / name / 'target' / 'a.bin').write_text('x', encoding='utf-8')
            (work / 'cargo' / 'Cargo.toml').write_text('[package]\n', encoding='utf-8')
            (work / 'tagged' / 'target' / 'CACHEDIR.TAG').write_text('Signature: x\n', encoding='utf-8')
            self._apply_to_idle_projects(home)
            self.assertTrue((work / 'plain' / 'target' / 'a.bin').exists())
            self.assertFalse((work / 'cargo' / 'target').exists())
            self.assertFalse((work / 'tagged' / 'target').exists())

    def test_managed_engine_with_tracked_files_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            engine = home / 'engines' / 'demo-old'
            _init_git_worktree(engine)
            with mock.patch.object(disk_hygiene, 'plan_managed_engines_retention',
                                   return_value=[(engine, 'managed_engines', 'superseded')]):
                self._apply_to_idle_projects(home)
            self.assertTrue((engine / 'tracked.py').exists())

    def test_data_artifacts_skip_scratch_when_git_cannot_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp).resolve()
            session = '3ab391e2-ff31-48ed-8e0c-eb0397eb29ec'
            workspace = data / 'orphan'
            (workspace / '.local' / 'tmp' / f'hub2-{session}').mkdir(parents=True)
            (workspace / '.git').write_text(f'gitdir: {data}/gone\n', encoding='utf-8')
            now = time.time()
            row = {
                'id': 'native-id', 'tag': f'task-hub2-{session}', 'workspace': str(workspace),
                'state': 'exited', 'worker_alive': False, 'containment_empty': True,
                'labels': {'hub.managed': 'true', 'hub.session': session},
                'updated_at_ms': int((now - 30 * 3600) * 1000),
            }
            self.assertEqual(list(disk_hygiene.data_artifacts(data, [row], now)), [])

    def test_skips_active_recent_open_and_denylisted_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            wt_recent = home / 'git' / 'demo-wt-recent'
            wt_open = home / 'git' / 'demo-wt-open'
            relay_wt = home / 'git' / 'relay'
            for p in (wt_recent, wt_open, relay_wt):
                _init_git_worktree(p)
                (p / '.venv').mkdir()
                (p / '.venv' / 'x').write_bytes(b'1' * 1024)

            now = 1_800_000_000.0
            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({
                'items': [
                    {'id': 's-recent', 'state': 'stopped', 'workspace': str(wt_recent), 'updated_at': now - 2 * 3600},
                    {'id': 's-open', 'state': 'failed', 'workspace': str(wt_open), 'updated_at': now - 48 * 3600},
                    {'id': 's-relay', 'state': 'archived', 'workspace': str(relay_wt), 'updated_at': now - 48 * 3600},
                ],
                'next_cursor': None,
            }), encoding='utf-8')

            with mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=({wt_open}, True)):
                res = disk_hygiene.run_hygiene(
                    apply=True, home=home, sessions_json=sessions_file,
                    extra_worktrees=[relay_wt], now_s=now, mount_path=home, include_docker=False,
                )
            self.assertEqual(res['total_bytes'], 0)
            self.assertTrue((wt_recent / '.venv').exists())
            self.assertTrue((wt_open / '.venv').exists())
            self.assertTrue((relay_wt / '.venv').exists())

    def test_managed_engines_retention_keeps_current_and_prunes_superseded(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            managed = home / '.config' / 'agent-hub' / 'managed-engines'
            managed.mkdir(parents=True)
            cur = managed / 'shared-codex-rev2'
            old = managed / 'shared-codex-rev1'
            cur_cache = cur / 'home' / '.cache' / 'uv'
            cur.mkdir()
            old.mkdir()
            cur_cache.mkdir(parents=True)
            (old / 'bin.dat').write_bytes(b'o' * 4096)
            (cur / 'bin.dat').write_bytes(b'c' * 4096)
            (cur_cache / 'wheel.whl').write_bytes(b'w' * 2048)
            (managed / 'state.json').write_text(json.dumps([
                {'label': 'shared-codex', 'revision': 'rev2', 'provider': 'codex'},
            ]), encoding='utf-8')

            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({'items': [], 'next_cursor': None}), encoding='utf-8')

            res = disk_hygiene.run_hygiene(
                apply=True, home=home, sessions_json=sessions_file, managed_root=managed, mount_path=home,
                include_docker=False,
            )
            self.assertTrue(cur.exists())
            self.assertFalse(old.exists())
            self.assertFalse(cur_cache.exists())
            self.assertGreater(res['categories_bytes']['managed_engines'], 0)

    def test_managed_engine_cache_with_git_checkout_inside_is_pruned(self):
        # uv keeps git checkouts (with .git dirs) inside its own cache; the
        # tracked-file walk must not keep an allowlisted cache dir forever.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            managed = home / '.config' / 'agent-hub' / 'managed-engines'
            cur = managed / 'shared-claude-rev1'
            uv_cache = cur / 'home' / '.cache' / 'uv'
            pw_cache = cur / 'home' / '.cache' / 'ms-playwright'
            checkout_git = uv_cache / 'git-v0' / 'checkouts' / 'abc' / 'def' / '.git'
            checkout_git.mkdir(parents=True)
            (checkout_git / 'config').write_bytes(b'g' * 512)
            (uv_cache / 'wheel.whl').write_bytes(b'w' * 2048)
            pw_cache.mkdir(parents=True)
            (pw_cache / 'browser.bin').write_bytes(b'b' * 4096)
            (managed / 'state.json').write_text(json.dumps([
                {'label': 'shared-claude', 'revision': 'rev1', 'provider': 'claude'},
            ]), encoding='utf-8')
            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({'items': [], 'next_cursor': None}), encoding='utf-8')

            res = disk_hygiene.run_hygiene(
                apply=True, home=home, sessions_json=sessions_file, managed_root=managed, mount_path=home,
                include_docker=False,
            )
            self.assertTrue(cur.exists())
            self.assertFalse(uv_cache.exists())
            self.assertFalse(pw_cache.exists())
            self.assertGreater(res['categories_bytes']['managed_engines'], 0)

    def _host_engines_fixture(self, home: Path, now: float) -> tuple[Path, Path, Path, Path]:
        host_root = home / '.config' / 'agent-hub' / 'host-engines'
        installs = host_root / 'installations'
        live = installs / 'opencode-live'
        orphan = installs / 'opencode-orphan1'
        other_engine = installs / 'claude-orphan1'
        young = installs / 'opencode-young1'
        unknown = installs / 'mystery-thing1'
        for tree in (live, orphan, other_engine, young, unknown):
            (tree / 'engine').mkdir(parents=True)
            (tree / 'engine' / 'bin.dat').write_bytes(b'x' * 4096)
        (host_root / 'ready.json').write_text(json.dumps({
            'opencode': {'path': str(live / 'engine' / 'bin.dat'), 'sha256': '0' * 64},
        }), encoding='utf-8')
        old_ts = now - 3 * 3600
        for tree in (orphan, other_engine, unknown):
            os.utime(tree, (old_ts, old_ts))
        os.utime(young, (now, now))
        return host_root, live, orphan, young

    def test_host_engines_plan_prunes_only_superseded_idle_installations(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            now = time.time()
            host_root, live, orphan, young = self._host_engines_fixture(home, now)
            planned = {p.name for p, _, _ in disk_hygiene.plan_host_engines_retention(
                host_root, [], disk_hygiene.default_denylist(home), now_s=now,
            )}
            self.assertEqual(planned, {'opencode-orphan1', 'claude-orphan1'})
            # A missing session inventory does not block planning (ready.json,
            # idle grace and the open scan gate removal); a session-referenced
            # tree is kept when an inventory is available.
            planned_no_sessions = {p.name for p, _, _ in disk_hygiene.plan_host_engines_retention(
                host_root, None, (), now_s=now)}
            self.assertEqual(planned_no_sessions, planned)
            referenced = [{'workspace': '/x/opencode-orphan1/engine'}]
            self.assertNotIn('opencode-orphan1', {
                p.name for p, _, _ in disk_hygiene.plan_host_engines_retention(
                    host_root, referenced, (), now_s=now)})
            # No ready.json fails closed.
            (host_root / 'ready.json').unlink()
            self.assertEqual(disk_hygiene.plan_host_engines_retention(
                host_root, [], (), now_s=now), [])

    def test_host_engines_retention_apply_keeps_live_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            now = time.time()
            host_root, live, orphan, young = self._host_engines_fixture(home, now)
            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({'items': [], 'next_cursor': None}), encoding='utf-8')
            res = disk_hygiene.run_hygiene(
                apply=True, home=home, sessions_json=sessions_file,
                host_engines_root=host_root, mount_path=home, include_docker=False, now_s=now,
            )
            self.assertTrue((live / 'engine' / 'bin.dat').exists())
            self.assertTrue(young.exists())
            self.assertFalse(orphan.exists())
            self.assertGreater(res['categories_bytes']['host_engines'], 0)

    def test_mountpoint_artifact_directory_is_never_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / 'work' / 'project'
            build = project / 'build'
            build.mkdir(parents=True)
            (build / 'a.bin').write_bytes(b'x' * 2048)
            now = 1_800_000_000.0
            old_ts = now - 48 * 3600
            for root_dir, _, files in os.walk(project):
                os.utime(root_dir, (old_ts, old_ts))
                for name in files:
                    os.utime(Path(root_dir) / name, (old_ts, old_ts))
            real_ismount = os.path.ismount
            with (
                mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=None),
                mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(set(), True)),
                mock.patch('os.path.ismount', side_effect=lambda p: real_ismount(p) or str(p).endswith('/build')),
            ):
                disk_hygiene.run_hygiene(
                    apply=True, home=home, include_docker=False, now_s=now, mount_path=home,
                )
            self.assertTrue((build / 'a.bin').exists())

    def test_min_used_pct_gate_and_denylist_and_project_dirs(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            academy = home / 'git' / 'academy'
            relay = home / 'git' / 'relay'
            reports = home / 'tmp' / 'agent-reports'
            recs = home / 'recordings'
            work_proj = home / 'work' / 'proj-a'
            for d in (academy, relay, reports, recs, work_proj):
                (d / 'node_modules' / 'pkg').mkdir(parents=True)
                (d / 'node_modules' / 'pkg' / 'a.js').write_bytes(b'x' * 1024)
            (work_proj / 'data.sqlite').write_bytes(b'db' * 512)
            (work_proj / '.env').write_text('SECRET=1\n', encoding='utf-8')

            now = 1_800_000_000.0
            old_ts = now - 48 * 3600
            for root_dir, _, files in os.walk(work_proj):
                os.utime(root_dir, (old_ts, old_ts))
                for f in files:
                    os.utime(Path(root_dir) / f, (old_ts, old_ts))

            # Below 85% threshold -> skipped
            with mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=80.0), \
                 mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=None):
                skipped_res = disk_hygiene.run_hygiene(
                    apply=True, home=home, min_used_pct=85.0, include_docker=False, now_s=now, mount_path=home,
                )
            self.assertEqual(skipped_res['total_bytes'], 0)
            self.assertTrue((work_proj / 'node_modules').exists())

            # At >= 85% threshold -> cleans work_proj/node_modules, never touches denylist or DB/.env
            with mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=86.0), \
                 mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=None):
                res = disk_hygiene.run_hygiene(
                    apply=True, home=home, min_used_pct=85.0, include_docker=False, now_s=now, mount_path=home,
                )
            self.assertFalse((work_proj / 'node_modules').exists())
            self.assertTrue((work_proj / 'data.sqlite').exists())
            self.assertTrue((work_proj / '.env').exists())
            self.assertTrue((academy / 'node_modules').exists())
            self.assertTrue((relay / 'node_modules').exists())
            self.assertTrue((reports / 'node_modules').exists())
            self.assertTrue((recs / 'node_modules').exists())
            self.assertGreater(res['categories_bytes']['node_modules'], 0)

    def test_prunes_merged_clean_worktree_but_preserves_unpushed_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            origin = home / 'origin.git'
            subprocess.run(['git', 'init', '--bare', '-q', str(origin)], check=True)
            main_repo = home / 'git' / 'demo-repo'
            _init_git_worktree(main_repo)
            subprocess.run(['git', 'branch', '-M', 'main'], cwd=main_repo, check=True)
            subprocess.run(['git', 'remote', 'add', 'origin', str(origin)], cwd=main_repo, check=True)
            subprocess.run(['git', 'push', '-q', '-u', 'origin', 'main'], cwd=main_repo, check=True)

            wt_merged = main_repo / '.local' / 'hub-worktrees' / ('a' * 64)
            wt_unpushed = main_repo / '.local' / 'hub-worktrees' / ('b' * 64)
            wt_merged.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'merged-br', str(wt_merged), 'origin/main'], cwd=main_repo, check=True)
            subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'unpushed-br', str(wt_unpushed), 'origin/main'], cwd=main_repo, check=True)
            (wt_unpushed / 'new.py').write_text('print(2)\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'new.py'], cwd=wt_unpushed, check=True)
            subprocess.run(['git', 'commit', '-q', '-m', 'unpushed'], cwd=wt_unpushed, check=True)

            now = 1_800_000_000.0
            sessions_file = home / 'sessions.json'
            sessions_file.write_text(json.dumps({
                'items': [
                    {'id': 's1', 'state': 'completed', 'workspace': str(wt_merged), 'updated_at': now - 48 * 3600},
                    {'id': 's2', 'state': 'completed', 'workspace': str(wt_unpushed), 'updated_at': now - 48 * 3600},
                ],
                'next_cursor': None,
            }), encoding='utf-8')

            res = disk_hygiene.run_hygiene(
                apply=True, home=home, sessions_json=sessions_file, include_docker=False, now_s=now, mount_path=home,
            )
            self.assertFalse(wt_merged.exists())
            self.assertTrue(wt_unpushed.exists())
            self.assertGreater(res['categories_bytes']['stale_worktrees'], 0)

    def test_keeps_merged_clean_worktree_that_holds_ignored_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo = home / 'git' / 'demo-repo'
            _init_git_worktree(repo)
            subprocess.run(['git', 'branch', '-M', 'main'], cwd=repo, check=True)
            (repo / '.git' / 'info' / 'exclude').write_text('.local/\n.tmp/\n.venv/\nbuild/\n', encoding='utf-8')
            cases = {
                'sqlite': '.tmp/local.sqlite3', 'dump': '.tmp/site.dump', 'media': '.tmp/talk.mp3',
                'archive': '.tmp/export.tar.gz', 'secret': '.tmp/.env',
                'build output': 'build/export.sqlite3', 'postgres': '.tmp/pgdata/base/1/1259',
                'image': '.tmp/shot.jpg', 'duckdb': '.tmp/local.duckdb',
                'cache': '.venv/lib/sample.zip', 'text': '.tmp/notes.txt',
            }
            worktrees = {}
            for name, relative in cases.items():
                worktrees[name] = repo / '.local' / 'hub-worktrees' / name
                subprocess.run(['git', 'worktree', 'add', '-q', '--detach', str(worktrees[name])], cwd=repo, check=True)
                data = worktrees[name] / relative
                data.parent.mkdir(parents=True)
                data.write_text('x', encoding='utf-8')
            worktrees['repository'] = repo / '.local' / 'hub-worktrees' / 'repository'
            subprocess.run(['git', 'worktree', 'add', '-q', '--detach', str(worktrees['repository'])], cwd=repo, check=True)
            _init_git_worktree(worktrees['repository'] / '.tmp' / 'clone')

            result = self._apply_to_idle_projects(home)

            self.assertEqual({name for name, path in worktrees.items() if not path.exists()}, {'cache', 'text'})
            self.assertTrue((worktrees['build output'] / 'build' / 'export.sqlite3').exists())
            reason = 'ignored_data:.tmp/local.sqlite3'
            self.assertIn({'path': str(worktrees['sqlite']), 'reason': reason}, result['skipped'])
            log = Path(result['log_path']).read_text(encoding='utf-8')
            self.assertIn(f"KEPT stale_worktrees {worktrees['sqlite']} ('{reason}')", log)

    def test_keeps_merged_worktree_with_unreadable_or_hidden_untracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo = home / 'git' / 'demo-repo'
            _init_git_worktree(repo)
            subprocess.run(['git', 'branch', '-M', 'main'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'status.showUntrackedFiles', 'no'], cwd=repo, check=True)
            (repo / '.git' / 'info' / 'exclude').write_text('.tmp/\n', encoding='utf-8')
            unreadable, hidden = (repo / '.local' / 'hub-worktrees' / name for name in ('unreadable', 'hidden'))
            for path in (unreadable, hidden):
                subprocess.run(['git', 'worktree', 'add', '-q', '--detach', str(path)], cwd=repo, check=True)
            (hidden / 'notes.txt').write_text('x', encoding='utf-8')
            locked = unreadable / '.tmp' / 'locked'
            locked.mkdir(parents=True)
            locked.chmod(0)
            try:
                self._apply_to_idle_projects(home)
                self.assertTrue((unreadable / '.git').exists())
                self.assertTrue((hidden / 'notes.txt').exists())
                self.assertFalse(disk_hygiene._safe_remove_dir(unreadable / '.tmp'))
            finally:
                if locked.exists():
                    locked.chmod(0o700)

    def test_no_artifact_cleanup_when_the_ignored_data_check_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo = home / 'git' / 'demo-repo'
            _init_git_worktree(repo)
            subprocess.run(['git', 'branch', '-M', 'main'], cwd=repo, check=True)
            (repo / '.git' / 'info' / 'exclude').write_text('build/\n', encoding='utf-8')
            worktree = repo / '.local' / 'hub-worktrees' / 'slow'
            subprocess.run(['git', 'worktree', 'add', '-q', '--detach', str(worktree)], cwd=repo, check=True)
            (worktree / 'build').mkdir()
            (worktree / 'build' / 'export.sqlite3').write_text('x', encoding='utf-8')
            with mock.patch.object(disk_hygiene, '_ignored_data', side_effect=subprocess.TimeoutExpired('git', 30)):
                self._apply_to_idle_projects(home)
            self.assertTrue((worktree / 'build' / 'export.sqlite3').exists())

    def test_missing_git_index_means_tracked_files_are_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / 'work' / 'project'
            _init_git_worktree(project)
            (project / 'build').mkdir()
            (project / 'build' / 'kept.txt').write_text('kept', encoding='utf-8')
            subprocess.run(['git', 'add', 'build'], cwd=project, check=True)
            subprocess.run(['git', 'commit', '-q', '-m', 'build'], cwd=project, check=True)
            (project / '.git' / 'index').unlink()
            self._apply_to_idle_projects(home)
            self.assertTrue((project / 'build' / 'kept.txt').exists())

    def test_uv_source_cache_marker_is_not_a_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp).resolve() / 'uv'
            (cache / 'sdists-v9').mkdir(parents=True)
            (cache / 'sdists-v9' / '.git').touch()
            self.assertFalse(disk_hygiene._may_hold_tracked_files(cache))
            (cache / 'sdists-v8').mkdir()
            (cache / 'sdists-v8' / '.git').symlink_to(cache / 'gone')
            self.assertTrue(disk_hygiene._may_hold_tracked_files(cache))
            (cache / 'sdists-v8' / '.git').unlink()
            (cache / 'other').mkdir()
            (cache / 'other' / '.git').touch()
            self.assertTrue(disk_hygiene._may_hold_tracked_files(cache))

    def _fake_oncall(self, tmp, rc=0):
        fake = Path(tmp) / 'oncall-send'
        captured = Path(tmp) / 'captured.txt'
        fake.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{captured}"\nexit {rc}\n', encoding='utf-8')
        fake.chmod(0o755)
        return fake, captured

    def test_ineffective_apply_run_above_threshold_alerts_oncall_once_per_12h(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, captured = self._fake_oncall(tmp)
            state = Path(tmp) / 'state'
            stuck = {'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 2 * 1024**2,
                     'cleanup_attempted': True, 'skipped': [{}, {}],
                     'actions': [{'status': 'REMOVE_FAILED'}, {'status': 'NO_CHANGE'}]}
            options = {'threshold_pct': 85.0, 'state_dir': state, 'oncall_bin': str(fake)}
            hour = 3600.0

            first = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0, **options)
            repeat = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0 + 0.5 * hour, **options)
            later = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0 + 11.5 * hour, **options)
            reminder = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0 + 12 * hour, **options)

            self.assertTrue(first['ok'])
            self.assertIsNone(repeat)
            self.assertIsNone(later)
            self.assertTrue(reminder['ok'])
            lines = captured.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn('[DISK HYGIENE INEFFECTIVE]', lines[0])
            self.assertIn('mount=/ used=99.0% >= 85%', lines[0])
            self.assertIn('reclaimed 0.00 GiB (< 1 GiB; actions=2 remove_failed=1 skipped=2)', lines[0])
            self.assertNotIn('exhausted', lines[0])

            # Recovery below the threshold ends the episode; the next one alerts at once.
            ok = {**stuck, 'used_pct_after': 70.0}
            self.assertIsNone(disk_hygiene.notify_ineffective_hygiene(ok, now_s=1000.0 + 13 * hour, **options))
            self.assertFalse((state / 'ineffective_state.json').exists())
            again = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0 + 14 * hour, **options)
            self.assertTrue(again['ok'])
            self.assertEqual(len(captured.read_text(encoding='utf-8').splitlines()), 3)

    def test_ineffective_alert_stays_quiet_when_not_applicable(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, captured = self._fake_oncall(tmp)
            options = {'state_dir': Path(tmp) / 'state', 'oncall_bin': str(fake), 'now_s': 1000.0}
            stuck = {'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 0, 'cleanup_attempted': True}
            cases = [
                ({**stuck, 'mode': 'dry-run'}, 85.0),             # dry run reclaims nothing by design
                (stuck, None),                                    # no threshold configured
                ({**stuck, 'used_pct_after': 84.9}, 85.0),        # below threshold
                ({**stuck, 'total_bytes': 1024**3}, 85.0),        # the run did reclaim 1 GiB
                ({**stuck, 'cleanup_attempted': False}, 85.0),    # the --min-used-pct gate skipped cleanup
                ({**stuck, 'used_pct_after': 84.0}, 80.0),        # cleanup starts at 80, alert floor is 85
            ]
            for result, threshold in cases:
                self.assertIsNone(disk_hygiene.notify_ineffective_hygiene(result, threshold_pct=threshold, **options))
            self.assertFalse(captured.exists())

    def test_ineffective_alert_retries_after_failed_or_missing_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state'
            stuck = {'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 0, 'cleanup_attempted': True}
            missing = disk_hygiene.notify_ineffective_hygiene(
                stuck, threshold_pct=85.0, state_dir=state, oncall_bin=str(Path(tmp) / 'absent'), now_s=1000.0)
            self.assertEqual((missing['ok'], missing['via']), (False, 'none'))
            failing, captured = self._fake_oncall(tmp, rc=1)
            failed = disk_hygiene.notify_ineffective_hygiene(
                stuck, threshold_pct=85.0, state_dir=state, oncall_bin=str(failing), now_s=1001.0)
            self.assertFalse(failed['ok'])
            self.assertFalse((state / 'ineffective_state.json').exists())
            working, captured = self._fake_oncall(tmp, rc=2)  # oncall-send: saved to inbox, no live pane
            sent = disk_hygiene.notify_ineffective_hygiene(
                stuck, threshold_pct=85.0, state_dir=state, oncall_bin=str(working), now_s=1002.0)
            self.assertTrue(sent['ok'])
            self.assertTrue((state / 'ineffective_state.json').is_file())

    def test_main_reports_ineffective_run_and_never_fails_the_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, captured = self._fake_oncall(tmp)
            result = {
                'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 0, 'total_gb': 0.0,
                'cleanup_attempted': True,
                'log_path': 'x', 'actions': [], 'daily_line': 'DAILY_HYGIENE_SUMMARY',
            }
            env = {'XDG_RUNTIME_DIR': tmp, 'HUB_DISK_ALERT_ONCALL_BIN': str(fake)}
            with mock.patch.object(disk_hygiene, 'run_hygiene', return_value=result), \
                    mock.patch.dict(disk_hygiene.os.environ, env), \
                    mock.patch('builtins.print') as out:
                self.assertEqual(disk_hygiene.main(['--apply', '--min-used-pct', '85']), 0)
            self.assertIn('[DISK HYGIENE INEFFECTIVE]', captured.read_text(encoding='utf-8'))
            self.assertIn(mock.call('INEFFECTIVE_HYGIENE_ALERT ok=True via=oncall-send'), out.call_args_list)
            self.assertTrue((Path(tmp) / 'hub-disk-hygiene' / 'ineffective_state.json').is_file())

    def test_run_hygiene_reports_mount_usage_for_the_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=91.239):
                res = disk_hygiene.run_hygiene(apply=False, home=home, include_docker=False,
                                               sessions_json=home / 'none.json', min_used_pct=85.0)
            self.assertEqual((res['mount'], res['used_pct_before'], res['used_pct_after']), ('/', 91.24, 91.24))
            self.assertIs(res['cleanup_attempted'], True)
            # 84.996% rounds to 85.0 for display, but the gate stayed closed: no alert.
            with mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=84.996):
                gated = disk_hygiene.run_hygiene(apply=True, home=home, include_docker=False,
                                                 sessions_json=home / 'none.json', min_used_pct=85.0)
            self.assertEqual((gated['used_pct_after'], gated['cleanup_attempted']), (85.0, False))
            self.assertIsNone(disk_hygiene.notify_ineffective_hygiene(
                gated, threshold_pct=85.0, state_dir=home / 'state', oncall_bin=str(home / 'absent')))

    def test_ineffective_alert_dedupes_after_sender_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, captured = self._fake_oncall(tmp)
            state = Path(tmp) / 'state'
            stuck = {'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 0, 'cleanup_attempted': True}
            options = {'threshold_pct': 85.0, 'state_dir': state, 'oncall_bin': str(fake)}
            timeout = subprocess.TimeoutExpired(cmd='oncall-send', timeout=150)
            with mock.patch.object(disk_hygiene.subprocess, 'run', side_effect=timeout) as run:
                hung = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0, **options)
                next_run = disk_hygiene.notify_ineffective_hygiene(stuck, now_s=1000.0 + 1800, **options)
            self.assertEqual((hung['ok'], hung['error'], hung['state_saved']), (False, 'TimeoutExpired', True))
            self.assertIsNone(next_run)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs['timeout'], 150)

    def test_main_survives_sender_noise_and_notifier_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            noisy = Path(tmp) / 'oncall-send'
            noisy.write_text("#!/usr/bin/env bash\nprintf '\\377\\376'\nexit 0\n", encoding='utf-8')
            noisy.chmod(0o755)
            result = {
                'mode': 'apply', 'mount': '/', 'used_pct_after': 99.0, 'total_bytes': 0, 'total_gb': 0.0,
                'cleanup_attempted': True, 'log_path': 'x', 'actions': [], 'daily_line': 'DAILY_HYGIENE_SUMMARY',
            }
            env = {'XDG_RUNTIME_DIR': tmp, 'HUB_DISK_ALERT_ONCALL_BIN': str(noisy)}
            with mock.patch.object(disk_hygiene, 'run_hygiene', return_value=dict(result)), \
                    mock.patch.dict(disk_hygiene.os.environ, env), mock.patch('builtins.print') as out:
                self.assertEqual(disk_hygiene.main(['--apply', '--min-used-pct', '85']), 0)
            self.assertIn(mock.call('INEFFECTIVE_HYGIENE_ALERT ok=True via=oncall-send'), out.call_args_list)
            with mock.patch.object(disk_hygiene, 'run_hygiene', return_value=dict(result)), \
                    mock.patch.object(disk_hygiene, 'notify_ineffective_hygiene', side_effect=RuntimeError('boom')), \
                    mock.patch('builtins.print') as out:
                self.assertEqual(disk_hygiene.main(['--apply', '--min-used-pct', '85', '--json']), 0)
            printed = json.loads(out.call_args.args[0])
            self.assertEqual(printed['ineffective_alert'], {'ok': False, 'via': 'error', 'error': 'RuntimeError'})

    def _set_tree_mtime(self, root: Path, ts: float) -> None:
        import os
        for cur, dirs, files in os.walk(root, followlinks=False):
            for name in files:
                p = Path(cur) / name
                if not p.is_symlink():
                    os.utime(p, (ts, ts))
            for name in dirs:
                p = Path(cur) / name
                if not p.is_symlink():
                    os.utime(p, (ts, ts))
        if not root.is_symlink():
            os.utime(root, (ts, ts))

    def test_data_hygiene_triggers_before_17pct_free_warn_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp).resolve() / 'data'
            home = Path(tmp).resolve() / 'home'
            sb = home / 'storagebox'
            mount.mkdir()
            sb.mkdir(parents=True)
            # 75% used and 22% free -> skipped cleanly before threshold
            with (
                mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=75.0),
                mock.patch.object(disk_hygiene, 'measure_mount_free_pct', return_value=22.0),
                mock.patch.object(disk_hygiene, 'native_session_inventory') as inv,
            ):
                self.assertEqual(disk_hygiene.run_data_hygiene(apply=False, mount=mount, home=home, storagebox=sb), 0)
                inv.assert_not_called()

            # On ext4 with 5% reserved blocks, 18.5% free corresponds to ~79.5% df Use% (<80% and <85%),
            # which must already trigger cleanup BEFORE hetzner-disk-check's 17% free warn threshold.
            with (
                mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=79.5),
                mock.patch.object(disk_hygiene, 'measure_mount_free_pct', return_value=18.5),
                mock.patch.object(disk_hygiene, 'native_session_inventory', return_value=[]) as inv,
                mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=[]),
                mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(set(), True)),
                mock.patch.object(Path, 'is_mount', return_value=True),
            ):
                self.assertEqual(disk_hygiene.run_data_hygiene(apply=False, mount=mount, home=home, storagebox=sb), 0)
                inv.assert_called_once()

    def test_data_hygiene_reclaims_idle_worktree_and_cargo_artifacts_while_preserving_protected_trees(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mount = base / 'data'
            home = base / 'home'
            sb = home / 'storagebox'
            mount.mkdir()
            sb.mkdir(parents=True)
            now = 1_800_000_000.0
            old = now - 48 * 3600

            # 1) Offloaded agent worktree on /data with untracked + tracked + protected build data
            wt = mount / 'agents' / 'pocketshell' / 'worktrees' / 'review-1'
            _init_git_worktree(wt)
            (wt / 'node_modules' / 'pkg').mkdir(parents=True)
            (wt / 'node_modules' / 'pkg' / 'https_key.pem').write_text('bundled fixture\n', encoding='utf-8')
            (wt / '.venv' / 'lib').mkdir(parents=True)
            (wt / '.venv' / 'lib' / 'credentials.py').write_text('package module\n', encoding='utf-8')
            (wt / '__pycache__').mkdir()
            (wt / '__pycache__' / 'mod.pyc').write_bytes(b'pyc')
            (wt / 'dist').mkdir()
            (wt / 'dist' / 'bundle.js').write_text('clean build\n', encoding='utf-8')
            # build/ containing a screenshot must be preserved!
            (wt / 'build').mkdir()
            (wt / 'build' / 'shot.png').write_bytes(b'PNG')
            # Tracked target/ file must be preserved!
            (wt / 'Cargo.toml').write_text('[package]\n', encoding='utf-8')
            (wt / 'target').mkdir()
            (wt / 'target' / 'tracked.txt').write_text('keep\n', encoding='utf-8')
            subprocess.run(['git', 'add', '-f', 'target/tracked.txt', 'Cargo.toml'], cwd=wt, check=True)
            subprocess.run(['git', 'commit', '-q', '-m', 'track target'], cwd=wt, check=True)
            self._set_tree_mtime(wt, old)

            # 2) Top-level offloaded task checkout (idle >24h) vs active native session checkout
            top_idle = mount / 'dtc-20261216-qa'
            _init_git_worktree(top_idle)
            (top_idle / '.venv').mkdir()
            (top_idle / '.venv' / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
            self._set_tree_mtime(top_idle, old)

            top_active = mount / 'dtc-20261216-active'
            _init_git_worktree(top_active)
            (top_active / '.venv').mkdir()
            (top_active / '.venv' / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
            self._set_tree_mtime(top_active, old)

            # 3) Non-worktree /data directories and standalone -venv symlink targets must never be touched
            for untouched in (
                mount / 'auroc-eval-models' / 'arm1' / '.venv',
                mount / 'alexey-offload' / 'writing-lab' / 'node_modules',
                mount / 'archive' / 'old' / 'node_modules',
                mount / 'tmp' / 'job1' / 'node_modules',
                mount / 'dtc-page-two-indexing-venv' / 'node_modules',
            ):
                untouched.mkdir(parents=True)
                (untouched / 'f').write_text('keep\n', encoding='utf-8')
                self._set_tree_mtime(untouched.parents[1] if untouched.parents[1] != mount else untouched.parent, old)

            # 4) /data/cargo-targets/<proj> with CACHEDIR.TAG cleans debug/release while keeping <proj> & CACHEDIR.TAG
            cargo_proj = mount / 'cargo-targets' / 'aplexer'
            (cargo_proj / 'debug').mkdir(parents=True)
            (cargo_proj / 'debug' / 'aplexer.d').write_text('dep\n', encoding='utf-8')
            (cargo_proj / 'release').mkdir()
            (cargo_proj / 'release' / 'aplexer').write_bytes(b'bin' * 100)
            (cargo_proj / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n', encoding='utf-8')
            self._set_tree_mtime(cargo_proj, old)

            untagged_cargo = mount / 'cargo-targets' / 'untagged'
            (untagged_cargo / 'debug').mkdir(parents=True)
            (untagged_cargo / 'debug' / 'keep').write_text('no cachedir tag\n', encoding='utf-8')
            self._set_tree_mtime(untagged_cargo, old)

            native_rows = [{
                'id': 'nat-active',
                'tag': 'task-hub2-active',
                'workspace': str(top_active),
                'state': 'running',
                'worker_alive': True,
                'containment_empty': False,
                'updated_at_ms': int(now * 1000),
            }]

            with (
                mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=88.0),
                mock.patch.object(disk_hygiene, 'measure_mount_free_pct', return_value=11.9),
                mock.patch.object(disk_hygiene, 'native_session_inventory', return_value=native_rows),
                mock.patch.object(disk_hygiene, 'load_hub_sessions', return_value=[]),
                mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(set(), True)),
                mock.patch.object(Path, 'is_mount', return_value=True),
            ):
                rc_dry = disk_hygiene.run_data_hygiene(
                    apply=False, mount=mount, home=home, storagebox=sb, now_s=now,
                )
                self.assertEqual(rc_dry, 0)
                self.assertTrue((wt / 'node_modules').exists())
                self.assertTrue((cargo_proj / 'debug').exists())

                rc_apply = disk_hygiene.run_data_hygiene(
                    apply=True, mount=mount, home=home, storagebox=sb, now_s=now,
                )
                self.assertEqual(rc_apply, 0)

            # Reclaimed
            self.assertFalse((wt / 'node_modules').exists())
            self.assertFalse((wt / '.venv').exists())
            self.assertFalse((wt / '__pycache__').exists())
            self.assertFalse((wt / 'dist').exists())
            self.assertFalse((top_idle / '.venv').exists())
            self.assertFalse((cargo_proj / 'debug').exists())
            self.assertFalse((cargo_proj / 'release').exists())

            # Preserved
            self.assertTrue(cargo_proj.is_dir())
            self.assertTrue((cargo_proj / 'CACHEDIR.TAG').is_file())
            self.assertTrue((untagged_cargo / 'debug' / 'keep').is_file())
            self.assertTrue((wt / 'build' / 'shot.png').is_file())
            self.assertTrue((wt / 'target' / 'tracked.txt').is_file())
            self.assertTrue((top_active / '.venv').is_dir())
            self.assertTrue((mount / 'auroc-eval-models' / 'arm1' / '.venv' / 'f').is_file())
            self.assertTrue((mount / 'alexey-offload' / 'writing-lab' / 'node_modules' / 'f').is_file())
            self.assertTrue((mount / 'archive' / 'old' / 'node_modules' / 'f').is_file())
            self.assertTrue((mount / 'tmp' / 'job1' / 'node_modules' / 'f').is_file())
            self.assertTrue((mount / 'dtc-page-two-indexing-venv' / 'node_modules' / 'f').is_file())

    def test_data_hygiene_fails_closed_when_native_inventory_unavailable_or_handle_opens_during_retire(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mount = base / 'data'
            home = base / 'home'
            sb = home / 'storagebox'
            mount.mkdir()
            sb.mkdir(parents=True)
            now = 1_800_000_000.0
            old = now - 48 * 3600

            wt = mount / 'dtc-20261216-busy'
            _init_git_worktree(wt)
            venv = wt / '.venv'
            venv.mkdir()
            busy_file = venv / 'lib.so'
            busy_file.write_bytes(b'shared')
            self._set_tree_mtime(wt, old)

            # 1) Native inventory timeout -> fails closed without deleting .venv
            with (
                mock.patch.object(disk_hygiene, 'measure_mount_used_pct', return_value=88.0),
                mock.patch.object(disk_hygiene, 'measure_mount_free_pct', return_value=11.9),
                mock.patch.object(disk_hygiene, 'native_session_inventory',
                                  side_effect=subprocess.TimeoutExpired('a', 30)),
                mock.patch.object(disk_hygiene, 'scan_open_paths', return_value=(set(), True)),
                mock.patch.object(Path, 'is_mount', return_value=True),
            ):
                rc = disk_hygiene.run_data_hygiene(apply=True, mount=mount, home=home, storagebox=sb, now_s=now)
            self.assertEqual(rc, 1)
            self.assertTrue(busy_file.is_file())

            # 2) Open handle during atomic retirement restores the directory untouched
            with busy_file.open('rb') as handle:
                self.assertFalse(
                    disk_hygiene.reclaim_data_rebuildable_dir(venv, 'venv', mount.stat().st_dev, set(), now - 86400)
                )
                self.assertEqual(handle.read(), b'shared')
            self.assertTrue(busy_file.is_file())


if __name__ == '__main__':
    unittest.main()
