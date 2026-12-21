"""Observer hooks fired on an event-loop thread run on a daemon thread.

On the gateway loop a hook's ``communicate()`` blocks every platform for up to its timeout (a
``fallback_activated`` hook fired during runtime resolution dropped Discord and Telegram on every
profile). An observer's result is ignored, so the caller need not wait."""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from agent.memory_provider import spawn_context_thread
from agent.shell_hooks.spec import ShellHookSpec

logger = logging.getLogger(__name__)

# Runs in flight per (event, command), capped so a script that hangs to its timeout cannot pile up threads.
MAX_IN_FLIGHT = 3
_in_flight: dict[tuple[str, str], int] = {}
_lock = threading.Lock()


def run_detached(spec: ShellHookSpec, run: Callable[[], Any]) -> None:
    """Call ``run`` on a daemon thread; the copied context keeps the firing profile's home and secret scope."""
    key = (spec.event, spec.command)
    with _lock:
        if _in_flight.get(key, 0) >= MAX_IN_FLIGHT:
            logger.warning("shell hook skipped: %d earlier runs still in flight (event=%s command=%s)",
                           MAX_IN_FLIGHT, spec.event, spec.command)
            return
        _in_flight[key] = _in_flight.get(key, 0) + 1

    def _release() -> None:
        with _lock:
            _in_flight[key] -= 1

    def _run() -> None:
        try:
            run()
        finally:
            _release()

    try:
        spawn_context_thread(_run, name=f"shell-hook-{spec.event}").start()
    except RuntimeError as exc:  # thread limit (cgroup TasksMax): skip rather than block the loop
        _release()
        logger.warning("shell hook skipped: cannot start its thread (event=%s command=%s): %s",
                       spec.event, spec.command, exc)
