"""TEMPORARY (t_e7703994): exit while the session-prompt hook worker is mid first dispatch. Remove before review.

usage: python scripts/ci/tmp_viewer_exit_probe.py DELAY_SECONDS
Opens one person prompt's hook (what the viewer-requests test's sudo prompt does), waits DELAY seconds,
then lets the interpreter exit. A faulthandler watchdog dumps every thread's stack and exits if the
process is still alive 20s later.
"""
import faulthandler
import os
import sys
import threading
import time

sys.path.insert(0, os.getcwd())
delay = float(sys.argv[1])
from gateway import session_prompt_hooks as sph  # noqa: E402

sph._enqueue("on_session_prompt", None, {"session_id": "chat", "kind": "sudo", "prompt_id": "srq-x",
                                         "execution_generation": None, "params": {"command": "id"}})
time.sleep(delay)
print(f"exiting after {delay}s; threads={[t.name for t in threading.enumerate()]}", flush=True)
faulthandler.dump_traceback_later(20, exit=True)
