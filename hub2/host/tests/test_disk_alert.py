"""Tests for agent_hub_host.disk_alert (AC2) and ops/lib/send.sh ENOSPC fallback (AC4)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hub_host import disk_alert

REPO_ROOT = Path(__file__).resolve().parents[3]
SEND_SH = REPO_ROOT / 'ops' / 'lib' / 'send.sh'


class DiskAlertAndSendTests(unittest.TestCase):
    def test_data_mail_at_85_percent_and_retry_after_failed_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(disk_alert, 'measure_mount_used_pct',
                                   return_value=(85.0, 15 * 1024**3, 100 * 1024**3)), \
                    mock.patch.object(disk_alert.subprocess, 'run',
                                      side_effect=[mock.Mock(returncode=1), mock.Mock(returncode=0)]) as send:
                options = {'mount': Path('/data'), 'state_dir': Path(tmp), 'mail_to': 'dev@dtcdev.click'}
                self.assertFalse(disk_alert.run_check(**options)['delivery']['ok'])
                self.assertTrue(disk_alert.run_check(**options)['delivery']['ok'])
                self.assertIsNone(disk_alert.run_check(**options)['delivery'])
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[0][-2:], ['--', 'dev@dtcdev.click'])
            self.assertIn(b'[DISK WARN]', send.call_args.kwargs['input'])
            self.assertIn(b'mount=/data', send.call_args.kwargs['input'])

    def test_early_warn_crit_and_24h_projected_fill_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state'
            fake_oncall = Path(tmp) / 'oncall-send'
            captured = Path(tmp) / 'captured.txt'
            fake_oncall.write_text(
                f'#!/usr/bin/env bash\necho "$@" >> "{captured}"\necho "STATUS=ok"\nexit 2\n',
                encoding='utf-8',
            )
            fake_oncall.chmod(0o755)

            # 85% -> WARN
            res_warn = disk_alert.run_check(
                mount=Path('/'), state_dir=state, force_used_pct=86.0, oncall_bin=str(fake_oncall),
            )
            self.assertEqual(res_warn['report']['level'], 'WARN')
            self.assertTrue(res_warn['delivery']['ok'])

            # 90% -> CRIT
            res_crit = disk_alert.run_check(
                mount=Path('/'), state_dir=state, force_used_pct=90.0, oncall_bin=str(fake_oncall),
            )
            self.assertEqual(res_crit['report']['level'], 'CRIT')
            self.assertTrue(res_crit['delivery']['ok'])

            # Projected fill <= 24h -> CRIT even if used% is low
            res_fill = disk_alert.run_check(
                mount=Path('/'), state_dir=state, force_used_pct=50.0, force_fill_hours=12.0,
                oncall_bin=str(fake_oncall),
            )
            self.assertEqual(res_fill['report']['level'], 'CRIT')
            text = captured.read_text(encoding='utf-8')
            self.assertIn('[DISK WARN]', text)
            self.assertIn('[DISK CRIT]', text)
            self.assertIn('projected fill in 12.0h', text)

    def test_oncall_send_enospc_fallback_to_tmpfs_and_drain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / 'bin'
            bin_dir.mkdir()
            oncall_bin = bin_dir / 'oncall-send'
            oncall_bin.write_text(SEND_SH.read_text(encoding='utf-8'), encoding='utf-8')
            oncall_bin.chmod(0o755)

            # Stub `a` CLI so send.sh exits 2 cleanly without touching live sessions
            fake_a = bin_dir / 'a'
            fake_a.write_text('#!/usr/bin/env bash\necho "[]"\n', encoding='utf-8')
            fake_a.chmod(0o755)

            primary = root / 'primary_inbox'
            tmpfs = root / 'tmpfs_inbox'
            env = {
                **os.environ,
                'HOME': str(root),
                'PATH': f"{bin_dir}:{os.environ.get('PATH', '')}",
                'OPS_INBOX_DIR': str(primary),
                'OPS_TMPFS_INBOX_DIR': str(tmpfs),
                'OPS_SIMULATE_ENOSPC': '1',
            }
            p1 = subprocess.run([str(oncall_bin), 'disk full alert'], env=env, capture_output=True, text=True, check=False)
            self.assertIn(p1.returncode, (0, 2))
            self.assertIn('STATUS=fallback_tmpfs', p1.stdout)
            self.assertIn('INBOX=saved_tmpfs', p1.stdout)
            self.assertEqual(len(list(tmpfs.glob('*.md'))), 1)
            self.assertEqual(len(list(primary.glob('*.md'))), 0)

            # Space returns: next send drains tmpfs into primary inbox
            env['OPS_SIMULATE_ENOSPC'] = '0'
            p2 = subprocess.run([str(oncall_bin), 'space recovered'], env=env, capture_output=True, text=True, check=False)
            self.assertIn(p2.returncode, (0, 2))
            self.assertIn('DRAINED=1', p2.stdout)
            self.assertIn('STATUS=ok', p2.stdout)
            self.assertEqual(len(list(tmpfs.glob('*.md'))), 0)
            self.assertEqual(len(list(primary.glob('*.md'))), 2)

    def test_dedupes_alert_at_90_pct_until_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state'
            fake_oncall = Path(tmp) / 'oncall-send'
            captured = Path(tmp) / 'captured.txt'
            fake_oncall.write_text(
                f'#!/usr/bin/env bash\necho "$@" >> "{captured}"\necho "STATUS=ok"\nexit 0\n',
                encoding='utf-8',
            )
            fake_oncall.chmod(0o755)

            with mock.patch.object(disk_alert, 'measure_mount_used_pct', return_value=(90.5, 10 * 1024**3, 100 * 1024**3)):
                r1 = disk_alert.run_check(mount=Path('/'), state_dir=state, oncall_bin=str(fake_oncall), now_s=1000.0)
                r2 = disk_alert.run_check(mount=Path('/'), state_dir=state, oncall_bin=str(fake_oncall), now_s=1000.0 + 6 * 3600)
            self.assertTrue(r1['delivery']['ok'])
            self.assertIsNone(r2['delivery'])
            self.assertEqual(len(captured.read_text(encoding='utf-8').splitlines()), 1)

            with mock.patch.object(disk_alert, 'measure_mount_used_pct', return_value=(70.0, 30 * 1024**3, 100 * 1024**3)):
                r_ok = disk_alert.run_check(mount=Path('/'), state_dir=state, oncall_bin=str(fake_oncall), now_s=1000.0 + 7 * 3600)
            self.assertEqual(r_ok['report']['level'], 'OK')

            with mock.patch.object(disk_alert, 'measure_mount_used_pct', return_value=(91.0, 9 * 1024**3, 100 * 1024**3)):
                r3 = disk_alert.run_check(mount=Path('/'), state_dir=state, oncall_bin=str(fake_oncall), now_s=1000.0 + 8 * 3600)
            self.assertTrue(r3['delivery']['ok'])
            self.assertEqual(len(captured.read_text(encoding='utf-8').splitlines()), 2)

    def test_long_episode_repeats_reminder_every_repeat_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state'
            fake_oncall = Path(tmp) / 'oncall-send'
            captured = Path(tmp) / 'captured.txt'
            fake_oncall.write_text(
                f'#!/usr/bin/env bash\necho "$@" >> "{captured}"\necho "STATUS=ok"\nexit 0\n',
                encoding='utf-8',
            )
            fake_oncall.chmod(0o755)
            options = {'mount': Path('/'), 'state_dir': state, 'oncall_bin': str(fake_oncall)}
            hour = 3600.0

            with mock.patch.object(disk_alert, 'measure_mount_used_pct', return_value=(96.0, 4 * 1024**3, 100 * 1024**3)):
                first = disk_alert.run_check(now_s=1000.0, **options)
                quiet = disk_alert.run_check(now_s=1000.0 + 11 * hour, **options)
                reminder = disk_alert.run_check(now_s=1000.0 + 12 * hour, **options)
                quiet_again = disk_alert.run_check(now_s=1000.0 + 13 * hour, **options)
                second_reminder = disk_alert.run_check(now_s=1000.0 + 24 * hour, **options)
                disabled = disk_alert.run_check(now_s=1000.0 + 90 * hour, repeat_hours=0, **options)

            self.assertTrue(first['delivery']['ok'])
            self.assertIsNone(quiet['delivery'])
            self.assertTrue(reminder['delivery']['ok'])
            self.assertIsNone(quiet_again['delivery'])
            self.assertTrue(second_reminder['delivery']['ok'])
            self.assertIsNone(disabled['delivery'])
            lines = captured.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 3)
            self.assertNotIn('REMINDER', lines[0])
            self.assertIn('[REMINDER: still CRIT after 12h]', lines[1])
            self.assertIn('[REMINDER: still CRIT after 24h]', lines[2])

    def test_reminder_fires_for_state_written_before_reminders_existed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'alert_state.json').write_text('{"level": "CRIT", "last_sent_ts": 1000.0}', encoding='utf-8')
            with mock.patch.object(disk_alert, 'measure_mount_used_pct',
                                   return_value=(95.8, 18 * 1024**3, 468 * 1024**3)), \
                    mock.patch.object(disk_alert.subprocess, 'run', return_value=mock.Mock(returncode=0)) as send:
                res = disk_alert.run_check(mount=Path('/data'), state_dir=state, mail_to='dev@dtcdev.click',
                                           now_s=1000.0 + 11 * 86400)
            self.assertTrue(res['delivery']['ok'])
            self.assertIn(b'[REMINDER: still CRIT after 264h]', send.call_args.kwargs['input'])

    def test_disk_timers_use_calendar_schedules(self):
        # Monotonic-only timers (OnBootSec/OnUnitActiveSec) stay "elapsed" forever
        # when re-enabled long after boot; that silenced the root alert for 11 days.
        for name in ('hub-disk-alert.timer', 'hub-disk-hygiene.timer', 'hub-data-alert.timer', 'hub-data-hygiene.timer'):
            text = (REPO_ROOT / 'ops' / 'systemd' / name).read_text(encoding='utf-8')
            directives = [line.split('=', 1)[0] for line in text.splitlines() if '=' in line and not line.startswith('#')]
            self.assertIn('OnCalendar', directives, name)
            self.assertNotIn('OnUnitActiveSec', directives, name)
            self.assertNotIn('OnBootSec', directives, name)


if __name__ == '__main__':
    unittest.main()
