"""Thread stacks of an event loop that is blocked but may yet recover (fork; ``shutdown_watchdog``).

A stall that recovers before the watchdog's final strike (a ~40 s block that drops a Discord websocket)
used to leave no stack anywhere: only the fatal strike dumped. The first missed probe of a stall dumps all
threads WHILE the loop is still blocked, rate-limited and size-capped.
"""

from __future__ import annotations

import contextlib
import faulthandler
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("gateway.shutdown_watchdog")  # the watchdog's own log lines

MIN_INTERVAL_S = 600.0
_MAX_BYTES = 5 * 1024 * 1024


def get_loop_stall_dump_path(home: Path) -> Path:
    return home / "logs" / "gateway-loop-stall.log"


def dump_loop_stall(last_dump: list, home: Path, *, probe_timeout: float, max_strikes: int,
                     min_interval: float = MIN_INTERVAL_S) -> bool:
    """Dump all thread stacks on a stall's first missed probe; never raises, never exits.

    Runs on the watchdog thread while the loop is still blocked, so the main thread's stack names the
    blocker. ``last_dump`` is a one-slot monotonic timestamp shared across stalls (rate limit). The
    file is rotated to ``.1`` past ``_MAX_BYTES``. Returns True when a dump was written.
    """
    now = time.monotonic()
    if now - last_dump[0] < min_interval:
        return False
    last_dump[0] = now
    path = get_loop_stall_dump_path(home)
    with contextlib.suppress(Exception):
        logger.warning(
            "Gateway event loop missed a liveness probe (blocked >%.0fs; restart after %d misses); "
            "dumping all thread stacks to %s", probe_timeout, max_strikes, path)
    with contextlib.suppress(OSError):
        if path.stat().st_size > _MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    header = {"event": "loop_liveness_probe_missed", "pid": os.getpid(),
              "blocked_at_least_s": probe_timeout, "fired_at": datetime.now(UTC).isoformat()}
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(Exception), open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(header, default=str) + "\n--- faulthandler dump (all threads) ---\n")
        fh.flush()
        faulthandler.dump_traceback(file=fh, all_threads=True)
        fh.write("--- end dump ---\n")
    return True
