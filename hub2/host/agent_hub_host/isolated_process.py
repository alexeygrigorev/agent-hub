"""Run a bounded helper child (git, its hooks) that can never take the host down.

Intake 6fef31d5: on DESKTOP-FP4OP26 a reconcile() salvage push ran the repo's
pre-push gate past the 30 s budget. subprocess.run killed git on timeout, the
hook tree shared the host's console, and the resulting console ^C raised
KeyboardInterrupt in `hub host serve` and ended run-host.ps1. On Windows the
child therefore gets its own process group and its own hidden console, its whole
tree is killed on timeout (grandchildren would otherwise hold the pipes open and
block the reconcile loop), and a KeyboardInterrupt that still arrives while the
child runs is converted into an ordinary subprocess failure.
"""
import logging
import os
import subprocess

CREATE_NEW_PROCESS_GROUP = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
ISOLATION_FLAGS = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW


class ChildInterrupted(subprocess.SubprocessError):
    """A console interrupt reached the host while an isolated child ran; the child was killed."""


def _windows():
    return os.name == 'nt'


def _kill_tree(process, popen):
    """Kill the child and every descendant (git hooks spawn sh/node/npm)."""
    try:
        popen(['taskkill', '/T', '/F', '/PID', str(process.pid)], stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              creationflags=ISOLATION_FLAGS).wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass


def run(argv, *, timeout=None, capture_output=False, check=False, windows=None,
        popen=None, **kwargs):
    """subprocess.run-compatible; isolated and tree-killed on Windows, plain elsewhere."""
    if not (_windows() if windows is None else windows):
        return subprocess.run(argv, timeout=timeout, capture_output=capture_output, check=check, **kwargs)
    popen = popen or subprocess.Popen
    if capture_output:
        kwargs['stdout'] = kwargs['stderr'] = subprocess.PIPE
    kwargs['creationflags'] = kwargs.get('creationflags', 0) | ISOLATION_FLAGS
    stdin = kwargs.pop('input', None)
    process = popen(argv, **kwargs)
    try:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process, popen)
            try:
                process.communicate(timeout=5)
            except (subprocess.SubprocessError, OSError, ValueError):
                pass
            raise subprocess.TimeoutExpired(argv, timeout) from None
        except KeyboardInterrupt:
            logging.getLogger(__name__).warning('Contained console interrupt during isolated child; killed it')
            _kill_tree(process, popen)
            raise ChildInterrupted(f'interrupted: {argv[0] if argv else "?"}') from None
    except BaseException:
        for stream in (process.stdout, process.stderr, process.stdin):
            try:
                stream and stream.close()
            except OSError:
                pass
        raise
    completed = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    if check:
        completed.check_returncode()
    return completed
