"""Whether a hook firing holds an event loop (fork; read by ``agent.shell_hooks.detached``).

The hook dispatcher runs a bounded callback on a worker thread while the firing thread waits on it, so
``asyncio.get_running_loop()`` there cannot see a loop the firing blocks. The dispatcher marks the
worker's context instead."""

from __future__ import annotations

import asyncio
import contextvars

_fired_on_event_loop: contextvars.ContextVar[bool] = contextvars.ContextVar("hook_fired_on_event_loop", default=False)


def on_event_loop_thread() -> bool:
    """Called on a loop's thread, or in a dispatcher worker for a firing made on one."""
    if _fired_on_event_loop.get():
        return True
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def mark_firing_thread(context: contextvars.Context) -> None:
    """Record in a worker's *context* whether the calling (firing) thread holds a loop."""
    context.run(_fired_on_event_loop.set, on_event_loop_thread())
