"""TEMPORARY (t_e7703994): exit-hang diagnostics for test_active_list_viewer_requests. Remove before review.

At session finish: list threads, then arm a faulthandler dump of every thread's stack 20s later, so a
process that hangs on its way out prints where each thread is stuck and exits instead of waiting for
the runner's file timeout.
"""
import faulthandler
import os
import sys
import threading
import time

_T0 = time.monotonic()


def _log(msg):
    print(f"[exit-diag {time.monotonic() - _T0:7.3f}] {msg}", file=sys.__stderr__, flush=True)


def pytest_sessionfinish(session, exitstatus):
    for t in threading.enumerate():
        _log(f"thread name={t.name!r} daemon={t.daemon}")
    faulthandler.dump_traceback_later(20, exit=True, file=sys.__stderr__)


def pytest_unconfigure(config):
    _log("unconfigure; threads=" + ",".join(t.name for t in threading.enumerate()))
    import atexit
    atexit.register(lambda: _log("atexit (registered last, runs first)"))


def _after_atexit():
    _log("threading atexit")


threading._register_atexit(_after_atexit) if hasattr(threading, "_register_atexit") else None
os.environ.setdefault("EXIT_DIAG", "1")
