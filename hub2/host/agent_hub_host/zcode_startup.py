"""Bound ZCode silent startup before first output with safe diagnostics.

Root-owned Fable P0 source fix for observed deployment canary 404f: the exact
ZCode (2fed lineage) child waits up to 900s before its first stdout line while
its buffered child stderr is suppressed (stderr DEVNULL), so a silent start
burns the normal Hub canary 120s capture budget
(`TRUSTED_FULL_CAPTURE_TIMEOUT_S = 120.0` in scripts/hub_start_canary.py)
with no failure or diagnostic.

This module adds a bounded pre-first-output failure/diagnostic path:

* effective startup deadline is min(STARTUP_DEADLINE_S, caller remaining
  budget) and never stretches the caller deadline; the default 90s plus
  bounded cleanup fits the existing 120s caller budget;
* stdout is polled for the first complete line without blocking past the
  deadline; stderr is retained concurrently in a bounded tail (never DEVNULL,
  never unbounded) so a briefly noisy child cannot deadlock the stdout wait
  and a silent child still leaves evidence;
* diagnostics are closed codes plus a truncated stderr tail only; argv,
  prompt, environment and credentials never enter the diagnostic;
* on first output the owned child stays alive for the normal provider/stream
  lifecycle and post-start idle behavior; on silent startup, early exit or
  error the owned child is killed, reaped and closed (only this handle, no
  numeric-PID/group or descendant signaling);
* profiles, quota and resource gates and actual provider calls are untouched:
  this helper takes an already-chosen argv and spawn function and never
  selects routes, checks quota, admits resources, installs runtimes or
  launches models itself.

Actual node-vs-upstream cause remains unproven; no resampling or runtime
acceptance is implied. Source-only fix with deterministic unit coverage.
"""

import os
import subprocess
import time

# Fits the 120s caller capture budget with cleanup margin; never stretched.
STARTUP_DEADLINE_S = 90.0
CLEANUP_S = 2.0
# One output line and the retained stderr tail stay small and never leak the
# full stream; prompt/env/credentials are never included regardless of size.
LINE_LIMIT = 4096
STDERR_LIMIT = 4096
POLL_S = 0.02


class StartupRefused(RuntimeError):
    """Only a closed code reaches callers; raw child text never escapes."""


def _fail(code):
    raise StartupRefused(code)


def _monotonic(clock):
    try:
        value = (clock or time.monotonic)()
    except Exception:
        _fail("zcode_startup_clock_unavailable")
    if type(value) not in (int, float) or value != value:
        _fail("zcode_startup_clock_invalid")
    return float(value)


def effective_deadline(timeout_s, caller_remaining_s):
    """Bounded startup deadline that never stretches the caller budget."""
    try:
        wanted = float(STARTUP_DEADLINE_S if timeout_s is None else timeout_s)
    except (TypeError, ValueError):
        _fail("zcode_startup_deadline_invalid")
    if not wanted == wanted or not 0 < wanted <= STARTUP_DEADLINE_S:
        _fail("zcode_startup_deadline_invalid")
    if caller_remaining_s is not None:
        try:
            remaining = float(caller_remaining_s)
        except (TypeError, ValueError):
            _fail("zcode_startup_deadline_invalid")
        if not remaining == remaining or not remaining > 0:
            _fail("zcode_startup_deadline")
        wanted = min(wanted, remaining)
    return wanted


def _set_nonblocking(pipe):
    try:
        fd = pipe.fileno()
    except Exception:
        return
    try:
        os.set_blocking(fd, False)
    except Exception:
        pass


def _try_read(pipe):
    """Non-blocking read: bytes, b'' on EOF, None when no data yet."""
    try:
        chunk = pipe.read(4096)
    except BlockingIOError:
        return None
    except (OSError, ValueError):
        return b""
    if chunk is None:
        return None
    if not isinstance(chunk, (bytes, bytearray)):
        return b""
    return bytes(chunk)


def _safe_tail(raw, limit=STDERR_LIMIT):
    tail = bytes(raw or b"")[-limit:]
    return tail.decode("utf-8", errors="replace")


def cleanup(child, timeout=CLEANUP_S):
    """Reap only the owned child handle; no group/descendant signaling."""
    if child is None:
        return False
    try:
        alive = child.poll() is None
    except Exception:
        alive = False
    if alive:
        try:
            child.kill()
        except Exception:
            pass
    try:
        child.wait(timeout=timeout)
    except Exception:
        pass
    for name in ("stdout", "stderr", "stdin"):
        try:
            pipe = getattr(child, name, None)
            if pipe is not None:
                pipe.close()
        except Exception:
            pass
    try:
        return child.poll() is not None
    except Exception:
        return False


def await_first_output(argv, *, spawn=None, clock=None, sleep=None,
                       timeout_s=None, caller_remaining_s=None,
                       line_limit=LINE_LIMIT, stderr_limit=STDERR_LIMIT):
    """Wait bounded for the first child stdout line; retain safe diagnostics.

    Returns (first_line_bytes, child, diagnostic) on success with the child
    still alive for normal post-start idle; the caller owns the child and
    must cleanup() it. Raises StartupRefused with a closed code on silent
    startup, early exit or error; the failed child is already reaped.
    Diagnostic holds only closed status, exit_code, stderr_tail (bounded,
    decoded with replacement) and elapsed_s; never argv/prompt/env.
    """
    if (not isinstance(argv, (list, tuple)) or not argv
            or not all(isinstance(a, str) and a and len(a) <= 8192 for a in argv)):
        _fail("zcode_startup_argv_invalid")
    if type(line_limit) is not int or not 0 < line_limit <= LINE_LIMIT:
        _fail("zcode_startup_deadline_invalid")
    if type(stderr_limit) is not int or not 0 < stderr_limit <= STDERR_LIMIT:
        _fail("zcode_startup_deadline_invalid")
    budget = effective_deadline(STARTUP_DEADLINE_S if timeout_s is None else timeout_s,
                                caller_remaining_s)
    start = _monotonic(clock)
    deadline = start + budget
    now_fn = lambda: _monotonic(clock)
    sleep_fn = sleep or time.sleep

    try:
        child = (spawn or subprocess.Popen)(
            list(argv), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
    except StartupRefused:
        raise
    except Exception:
        _fail("zcode_startup_spawn_failed")

    for pipe in (getattr(child, "stdout", None), getattr(child, "stderr", None)):
        if pipe is not None:
            _set_nonblocking(pipe)

    out, err = bytearray(), bytearray()
    first_line = None

    def refuse(code, status, exit_code):
        diagnostic = {"status": status,
                      "exit_code": exit_code if type(exit_code) is int else None,
                      "stderr_tail": _safe_tail(err, stderr_limit),
                      "elapsed_s": round(max(0.0, now_fn() - start), 3)}
        cleanup(child)
        error = StartupRefused(code)
        error.diagnostic = diagnostic
        raise error

    try:
        while True:
            now = now_fn()
            if now >= deadline:
                break
            chunk = None
            try:
                stdout = getattr(child, "stdout", None)
                chunk = _try_read(stdout) if stdout is not None else b""
            except Exception:
                chunk = b""
            if chunk:
                out.extend(chunk[:max(0, line_limit + 1 - len(out))])
                if len(out) > line_limit:
                    refuse("zcode_startup_output_invalid", "invalid", None)
                if b"\n" in out:
                    first_line = bytes(out.split(b"\n", 1)[0].split(b"\r", 1)[0][:line_limit])
                    break
                if len(chunk) == 0:
                    pass  # EOF without a first line falls through to exit check.
            try:
                stderr = getattr(child, "stderr", None)
                echunk = _try_read(stderr) if stderr is not None else b""
            except Exception:
                echunk = b""
            if echunk:
                err.extend(echunk)
                if len(err) > stderr_limit:
                    del err[:len(err) - stderr_limit]
            try:
                code = child.poll()
            except Exception:
                code = None
            if code is not None:
                # Drain what is already available without blocking past budget.
                for _ in range(4):
                    try:
                        extra = _try_read(getattr(child, "stdout", None))
                    except Exception:
                        extra = b""
                    if extra:
                        out.extend(extra[:max(0, line_limit + 1 - len(out))])
                        if b"\n" in out:
                            first_line = bytes(out.split(b"\n", 1)[0].split(b"\r", 1)[0][:line_limit])
                            break
                    else:
                        break
                if first_line is not None:
                    break
                try:
                    for _ in range(4):
                        try:
                            extra = _try_read(getattr(child, "stderr", None))
                        except Exception:
                            extra = b""
                        if not extra:
                            break
                        err.extend(extra)
                        if len(err) > stderr_limit:
                            del err[:len(err) - stderr_limit]
                except Exception:
                    pass
                if code == 0:
                    refuse("zcode_startup_early_exit", "early_exit", code)
                refuse("zcode_startup_error", "error", code)
            if not chunk and not echunk:
                # Nothing new; avoid a hot loop without stretching the deadline.
                try:
                    remaining = deadline - now_fn()
                    sleep_fn(min(POLL_S, max(0.0, remaining)))
                except StartupRefused:
                    raise
                except Exception:
                    pass
            # Loop re-checks the deadline before the next read.
        if first_line is not None:
            try:
                alive = child.poll() is None
            except Exception:
                alive = False
            if not alive:
                refuse("zcode_startup_error", "error", None)
            # Retain concurrently buffered stderr without blocking past budget.
            for _ in range(4):
                try:
                    extra = _try_read(getattr(child, "stderr", None))
                except Exception:
                    extra = b""
                if not extra:
                    break
                err.extend(extra)
                if len(err) > stderr_limit:
                    del err[:len(err) - stderr_limit]
            elapsed = max(0.0, now_fn() - start)
            diagnostic = {"status": "first_output",
                          "exit_code": None,
                          "stderr_tail": _safe_tail(err, stderr_limit),
                          "elapsed_s": round(elapsed, 3)}
            return first_line, child, diagnostic
        refuse("zcode_startup_silent", "silent", None)
    except StartupRefused:
        raise
