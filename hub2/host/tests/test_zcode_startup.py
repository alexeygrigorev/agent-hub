"""Deterministic coverage for bounded ZCode silent startup (intake 7a5d14ea).

Fake spawn/clock/sleep only; no provider, model, runtime or Hub call.
"""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_hub_host import zcode_startup as startup


SECRET_PROMPT = "SECRET-PROMPT-token-abc123"
SECRET_ENV = "SECRET-ENV-credential-xyz789"


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class FakePipe:
    """Non-blocking semantics: BlockingIOError means no data yet, b'' is EOF."""

    def __init__(self, chunks=(), eof=False):
        self.chunks = [bytes(c) for c in chunks]
        self.eof = eof
        self.closed = False

    def read(self, n):
        if self.closed:
            return b""
        if self.chunks:
            return self.chunks.pop(0)
        if self.eof:
            return b""
        raise BlockingIOError()

    def close(self):
        self.closed = True

    def fileno(self):
        raise OSError("fake has no fd")


class FakeChild:
    def __init__(self, stdout_chunks=(), stderr_chunks=(), eof=False,
                 exit_code=None, clock=None):
        self.stdout = FakePipe(stdout_chunks, eof=eof)
        self.stderr = FakePipe(stderr_chunks, eof=eof)
        self._exit = exit_code
        self.kills = 0
        self.waits = []
        self.clock = clock

    def poll(self):
        return self._exit

    def kill(self):
        self.kills += 1
        if self._exit is None:
            self._exit = -9

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self._exit is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self._exit


def run(argv, child, clock, timeout_s=5.0, **kwargs):
    calls = []

    def spawn(a, **kw):
        calls.append((list(a), dict(kw)))
        return child

    def sleep(s):
        clock.value += max(0.0, float(s))

    return startup.await_first_output(
        argv, spawn=spawn, clock=clock, sleep=sleep,
        timeout_s=timeout_s, **kwargs), calls


class ZCodeStartupTests(unittest.TestCase):
    def test_silent_startup_times_out_and_cleans_owned_child(self):
        clock = Clock()
        child = FakeChild(stdout_chunks=(), stderr_chunks=(b"booting\n",), eof=False,
                          exit_code=None, clock=clock)
        with self.assertRaises(startup.StartupRefused) as caught:
            run(["zcodex", "exec", SECRET_PROMPT], child, clock, timeout_s=1.0)
        self.assertEqual(caught.exception.args, ("zcode_startup_silent",))
        diag = caught.exception.diagnostic
        self.assertEqual(diag["status"], "silent")
        self.assertIsNone(diag["exit_code"])
        self.assertIn("booting", diag["stderr_tail"])
        self.assertNotIn(SECRET_PROMPT, diag["stderr_tail"])
        self.assertNotIn(SECRET_ENV, str(diag))
        self.assertLessEqual(diag["elapsed_s"], 1.5)
        # Owned child was killed, reaped and closed; no descendant signaling.
        self.assertEqual(child.kills, 1)
        self.assertTrue(child.waits)
        self.assertTrue(child.stdout.closed and child.stderr.closed)
        self.assertIsNotNone(child.poll())

    def test_first_line_success_leaves_child_alive_for_idle(self):
        clock = Clock()
        child = FakeChild(stdout_chunks=(b"hello zcode\n",), stderr_chunks=(b"note\n",),
                          eof=False, exit_code=None, clock=clock)
        (result, calls) = run(["zcodex", "exec", SECRET_PROMPT], child, clock, timeout_s=5.0)
        line, owned, diag = result
        self.assertEqual(line, b"hello zcode")
        self.assertIs(owned, child)
        self.assertEqual(diag["status"], "first_output")
        self.assertIn("note", diag["stderr_tail"])
        # Post-first-output idle preserved: child still running, not killed.
        self.assertEqual(child.kills, 0)
        self.assertIsNone(child.poll())
        self.assertFalse(child.stdout.closed)
        # Caller still owns cleanup afterwards.
        self.assertTrue(startup.cleanup(child))
        self.assertIsNotNone(child.poll())

    def test_normal_child_exit_before_first_line_reports_early_exit(self):
        clock = Clock()
        child = FakeChild(stdout_chunks=(), stderr_chunks=(), eof=True,
                          exit_code=0, clock=clock)
        with self.assertRaises(startup.StartupRefused) as caught:
            run(["zcodex", "exec"], child, clock, timeout_s=5.0)
        self.assertEqual(caught.exception.args, ("zcode_startup_early_exit",))
        self.assertEqual(caught.exception.diagnostic["status"], "early_exit")
        self.assertEqual(caught.exception.diagnostic["exit_code"], 0)
        self.assertTrue(child.stdout.closed)

    def test_child_error_reports_safe_stderr_tail_without_leak(self):
        clock = Clock()
        secret_argv = ["zcodex", "exec", SECRET_PROMPT]
        child = FakeChild(stdout_chunks=(), stderr_chunks=(b"fatal: bad auth\n",),
                          eof=True, exit_code=3, clock=clock)
        with self.assertRaises(startup.StartupRefused) as caught:
            run(secret_argv, child, clock, timeout_s=5.0)
        self.assertEqual(caught.exception.args, ("zcode_startup_error",))
        diag = caught.exception.diagnostic
        self.assertEqual(diag["exit_code"], 3)
        self.assertIn("fatal", diag["stderr_tail"])
        # Diagnostic never carries argv/prompt/env/credentials.
        blob = str(diag) + str(caught.exception.args)
        self.assertNotIn(SECRET_PROMPT, blob)
        self.assertNotIn(SECRET_ENV, blob)
        self.assertNotIn("zcodex", diag["stderr_tail"] + str(diag["exit_code"]))

    def test_owned_child_cleanup_kills_and_reaps(self):
        child = FakeChild(stdout_chunks=(), stderr_chunks=(), eof=False, exit_code=None)
        self.assertIsNone(child.poll())
        self.assertTrue(startup.cleanup(child))
        self.assertEqual(child.kills, 1)
        self.assertIsNotNone(child.poll())
        self.assertTrue(child.stdout.closed and child.stderr.closed)

    def test_post_first_output_idle_child_stays_running(self):
        clock = Clock()
        child = FakeChild(stdout_chunks=(b"first\n",), stderr_chunks=(),
                          eof=False, exit_code=None, clock=clock)
        (result, _) = run(["zcodex", "exec"], child, clock, timeout_s=5.0)
        _, owned, _ = result
        # Idle behavior: still running right after first output and a tick later.
        self.assertIsNone(owned.poll())
        clock.value += 10.0
        self.assertIsNone(owned.poll())
        self.assertEqual(owned.kills, 0)
        startup.cleanup(owned)

    def test_startup_deadline_fits_caller_budget_without_stretch(self):
        self.assertLessEqual(startup.STARTUP_DEADLINE_S, 120.0)
        # Caller budget clips the deadline; it is never stretched.
        self.assertEqual(startup.effective_deadline(None, 30.0), 30.0)
        self.assertEqual(startup.effective_deadline(90.0, 10.0), 10.0)
        self.assertEqual(startup.effective_deadline(None, None), startup.STARTUP_DEADLINE_S)
        with self.assertRaises(startup.StartupRefused):
            startup.effective_deadline(None, 0.0)
        with self.assertRaises(startup.StartupRefused):
            startup.effective_deadline(900.0, None)

    def test_spawn_uses_pipes_not_devnull_and_never_rewrites_env(self):
        clock = Clock()
        child = FakeChild(stdout_chunks=(b"ok\n",), eof=False, exit_code=None)
        (_, calls) = run(["zcodex", "exec"], child, clock, timeout_s=1.0)
        _, kwargs = calls[0]
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.PIPE)
        self.assertNotIn("env", kwargs)
        startup.cleanup(child)


if __name__ == "__main__":
    unittest.main()
