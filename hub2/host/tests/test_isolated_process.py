"""Intake 6fef31d5: a timed-out or interrupted git child cannot take the Windows host down."""
import subprocess
import sys
import unittest
from unittest.mock import patch

from agent_hub_host import isolated_process
from agent_hub_host.isolated_process import ISOLATION_FLAGS, ChildInterrupted, run


class FakeChild:
    def __init__(self, behaviour):
        self.behaviour, self.pid, self.returncode = behaviour, 4242, 0
        self.stdout = self.stderr = self.stdin = None
        self.killed = False
        self.calls = 0

    def communicate(self, data=None, timeout=None):
        self.calls += 1
        if self.calls == 1 and self.behaviour is not None:
            raise self.behaviour
        return 'out', 'err'

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class FakePopen:
    def __init__(self, behaviour=None):
        self.behaviour, self.spawned = behaviour, []

    def __call__(self, argv, **kwargs):
        child = FakeChild(self.behaviour if not self.spawned else None)
        self.spawned.append((argv, kwargs, child))
        return child


class IsolatedProcessTests(unittest.TestCase):
    def test_windows_child_gets_own_process_group_and_hidden_console(self):
        popen = FakePopen()
        result = run(['git', 'status'], capture_output=True, text=True, timeout=5, windows=True, popen=popen)
        argv, kwargs, _ = popen.spawned[0]
        self.assertEqual(kwargs['creationflags'] & ISOLATION_FLAGS, ISOLATION_FLAGS)
        self.assertEqual((kwargs['stdout'], kwargs['stderr']), (subprocess.PIPE, subprocess.PIPE))
        self.assertEqual((result.returncode, result.stdout), (0, 'out'))

    def test_windows_timeout_kills_the_whole_tree_and_raises_timeout(self):
        popen = FakePopen(subprocess.TimeoutExpired('git', 1))
        with self.assertRaises(subprocess.TimeoutExpired):
            run(['git', 'push'], capture_output=True, timeout=1, windows=True, popen=popen)
        (_, _, child), (killer, killer_kwargs, _) = popen.spawned
        self.assertEqual(killer, ['taskkill', '/T', '/F', '/PID', '4242'])
        self.assertEqual(killer_kwargs['creationflags'], ISOLATION_FLAGS)
        self.assertTrue(child.killed)

    def test_windows_console_interrupt_is_contained_as_subprocess_error(self):
        popen = FakePopen(KeyboardInterrupt())
        with self.assertRaises(ChildInterrupted) as caught:
            run(['git', 'push'], timeout=30, windows=True, popen=popen)
        self.assertIsInstance(caught.exception, subprocess.SubprocessError)
        self.assertNotIsInstance(caught.exception, KeyboardInterrupt)
        self.assertEqual(popen.spawned[1][0][:3], ['taskkill', '/T', '/F'])

    def test_posix_delegates_to_subprocess_run(self):
        with patch.object(isolated_process.subprocess, 'run', return_value='done') as plain:
            self.assertEqual(run(['git'], timeout=3, windows=False), 'done')
        plain.assert_called_once_with(['git'], timeout=3, capture_output=False, check=False)

    @unittest.skipUnless(sys.platform == 'win32', 'real Windows console isolation')
    def test_real_windows_timeout_returns_promptly(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run([sys.executable, '-c', 'import subprocess,sys; subprocess.run([sys.executable,"-c","import time; time.sleep(60)"])'],
                capture_output=True, timeout=2)


if __name__ == '__main__':
    unittest.main()
