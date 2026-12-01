"""Slowed monotonic clock for tests of fixed real-time protocol windows.

The quota dispatcher keeps fixed 150 ms holds (broker exchanges, offers, the
primary prelude). That is production policy, so tests do not widen it. On a
loaded CI runner, though, a scheduler stall of more than 150 ms would expire a
hold that an idle host meets easily, and the test would fail even though the
code is correct.

``DilatedClock`` runs the monotonic clock ``scale`` times slower than real
time and stretches ``select`` timeouts by the same factor. Every fixed window
then keeps its protocol meaning but lasts ``scale`` times longer in real time.
Waits still wake as soon as their event arrives, so an idle run is not slower.
Idle poll ticks shorter than ``POLL_TICK`` stay real. The windows stay
bounded, so a real hang still fails.

``child_argv`` starts a Python child under the same clock (same origin and
scale), so absolute deadlines passed across the process boundary stay
consistent.
"""
import contextlib
import select
import time
from unittest import mock

_REAL_MONOTONIC = time.monotonic
_REAL_SELECT = select.select

# 150 ms holds become 15 s of real time: far beyond any runner stall we have
# seen, still well inside the per-job CI timeouts.
DEFAULT_SCALE = 100.0

# Shorter select timeouts are idle poll ticks (the broker owner loop uses
# 10 ms), not protocol windows; stretching them would only slow every loop.
# A deadline wait with less than this left is in the last few percent of a
# window that has already lasted ``scale`` times its nominal length.
POLL_TICK = 0.02

_CHILD_BOOT = (
    "import runpy,select,sys,time\n"
    "o,s=float(sys.argv[1]),float(sys.argv[2]);r=time.monotonic;rs=select.select\n"
    "time.monotonic=lambda:o+(r()-o)/s\n"
    "time.monotonic_ns=lambda:int(time.monotonic()*1e9)\n"
    "select.select=lambda a,b,c,t=None:rs(a,b,c,t if t is None or t<" + repr(POLL_TICK) + " else t*s)\n"
    "sys.argv=sys.argv[3:]\n"
    "runpy.run_path(sys.argv[0],run_name='__main__')\n"
)


class DilatedClock:
    def __init__(self, scale=DEFAULT_SCALE):
        self.scale = float(scale)
        self.origin = _REAL_MONOTONIC()

    def __call__(self):
        return self.origin + (_REAL_MONOTONIC() - self.origin) / self.scale

    def ns(self):
        return int(self() * 1e9)

    def select(self, r, w, x, timeout=None):
        if timeout is not None and timeout >= POLL_TICK:
            timeout *= self.scale
        return _REAL_SELECT(r, w, x, timeout)

    @contextlib.contextmanager
    def installed(self, *, stretch_select=True):
        """Patch time.monotonic(_ns) (and select.select) process-wide.

        Code that captured ``time.monotonic`` at definition time (default
        ``now=`` arguments) keeps the real clock; pass ``now=clock`` there.
        """
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch("time.monotonic", self))
            stack.enter_context(mock.patch("time.monotonic_ns", self.ns))
            if stretch_select:
                stack.enter_context(mock.patch("select.select", self.select))
            yield self

    def child_argv(self, python, script, *args):
        """argv that runs ``python script args...`` under this same clock."""
        return [python, "-I", "-c", _CHILD_BOOT, repr(self.origin), repr(self.scale), str(script), *map(str, args)]
