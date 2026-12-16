"""Exercise the actual pull coordinator with hermetic SSH/rsync/alert stubs."""
import os
import hashlib
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/hub2-backup-pull.sh'


class PullTest(unittest.TestCase):
    def test_success_and_failed_probe_never_mail(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root)
            calls = p / 'calls'
            for name, body in {
                'ssh': 'exit "${SSH_RESULT:-0}"',
                'rsync': 'printf "rsync\\n" >> "$CALLS"',
                'monitor': 'printf "%s\\n" "$*" >> "$CALLS"',
            }.items():
                stub = p / name
                stub.write_text('#!/bin/bash\n' + body + '\n')
                stub.chmod(0o755)
            config = p / 'config'
            config.write_text(f'''VM_HOST=fixture.invalid
SSH_KEY={p}/key
BACKUP_DIR={p}/local
STORAGEBOX_DIR={p}/mirror
STATE_DIR={p}/state
STALENESS_SCRIPT={p}/monitor
''')
            env = dict(os.environ, PATH=f'{p}:' + os.environ['PATH'],
                       HUB2_BACKUP_PULL_ENV_FILE=str(config), CALLS=str(calls))
            ok = subprocess.run(['bash', str(SCRIPT), '--no-mail'], env=env, capture_output=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(calls.read_text().splitlines(), ['rsync', 'rsync', '--check-only'])
            calls.unlink()
            failed = subprocess.run(['bash', str(SCRIPT), '--no-mail'],
                                    env=dict(env, SSH_RESULT='42'), capture_output=True)
            self.assertEqual(failed.returncode, 42)
            self.assertIn('--backup-failed', calls.read_text())
            self.assertIn('--no-mail', calls.read_text())
            self.assertNotIn('rsync', calls.read_text())
            calls.unlink()
            scheduled = subprocess.run(['bash', str(SCRIPT)],
                                       env=dict(env, SSH_RESULT='42'), capture_output=True)
            self.assertEqual(scheduled.returncode, 42)
            self.assertIn('--backup-failed', calls.read_text())
            self.assertNotIn('--no-mail', calls.read_text())

    def test_vm_offload_requires_matching_independent_archive(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root)
            record = p / 'verified.txt'
            rel = '2026/12/01/hub2-db-20261201T0420+0100.tar.gz'
            for name in ('local', 'storage'):
                archive = p / name / rel
                archive.parent.mkdir(parents=True)
                archive.write_bytes(b'validated snapshot')
            for name, body in {
                'findmnt': 'echo fuse.sshfs',
                'rsync': 'exit 0',
                'monitor': 'exit 0',
                'ssh': '''case "${*: -1}" in
  *"find /var/backups/hub-do"*) printf "%s\\n" "$REL" ;;
  *"flock -n"*) cat >"$RECORD" ;;
esac''',
            }.items():
                stub = p / name
                stub.write_text('#!/bin/bash\n' + body + '\n')
                stub.chmod(0o755)
            config = p / 'config'
            config.write_text(f'''VM_HOST=fixture.invalid
SSH_KEY={p}/key
BACKUP_DIR={p}/local
STORAGEBOX_DIR={p}/storage
STATE_DIR={p}/state
STALENESS_SCRIPT={p}/monitor
HUB2_VM_CACHE_DAYS=7
''')
            env = dict(os.environ, PATH=f'{p}:' + os.environ['PATH'],
                       HUB2_BACKUP_PULL_ENV_FILE=str(config), REL=rel, RECORD=str(record))
            ok = subprocess.run(['bash', str(SCRIPT), '--no-mail'], env=env, capture_output=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            expected = hashlib.sha256(b'validated snapshot').hexdigest()
            self.assertIn(f'{expected} {rel}\n', record.read_text())
            remote_script = (record.read_text()
                             .replace('primary=/var/backups/hub-do', f'primary={p}/vm-primary')
                             .replace('mirror=/var/backups/hub-do-mirror', f'mirror={p}/vm-mirror'))
            primary = p / 'vm-primary' / rel
            mirror = p / 'vm-mirror' / rel
            for archive in (primary, mirror):
                archive.parent.mkdir(parents=True)
                archive.write_bytes(b'validated snapshot')
                old = time.time() - 8 * 86400
                os.utime(archive, (old, old))
            mirror.write_bytes(b'wrong VM mirror')
            mismatch = subprocess.run(['bash', '-s', '--', '6'], input=remote_script, text=True)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertTrue(primary.exists() and mirror.exists())
            mirror.write_bytes(b'validated snapshot')
            removed = subprocess.run(['bash', '-s', '--', '6'], input=remote_script, text=True)
            self.assertEqual(removed.returncode, 0)
            self.assertFalse(primary.exists() or mirror.exists())
            self.assertTrue((p / 'local' / rel).exists() and (p / 'storage' / rel).exists())
            record.unlink()

            (p / 'storage' / rel).write_bytes(b'different')
            failed = subprocess.run(['bash', str(SCRIPT), '--no-mail'], env=env, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(record.exists(), 'checksum mismatch must never send a prune receipt')
