"""No full garbage collection while a call's speech plays.

A full collection of the gateway's heap takes 200-300 ms with the GIL held, so discord.py's sender thread
sends nothing for that long and the call hears a crack. Python starts one by itself whenever enough new
objects outlived the younger collections, mid-reply included. While anything speaks, those automatic full
collections wait; the younger ones, a few ms each, still run. An overdue one runs soon after the speech.
"""

from __future__ import annotations

import contextlib
import gc
from typing import Iterator

_NEVER = 1 << 30

_holders = 0
_threshold = 0  # the full-collection threshold to put back


@contextlib.contextmanager
def full_collections_held() -> Iterator[None]:
    """Hold off automatic full collections until the last holder leaves. Event loop only."""
    global _holders, _threshold
    young, middle, full = gc.get_threshold()
    if _holders == 0:
        _threshold = full
        gc.set_threshold(young, middle, _NEVER)
    _holders += 1
    try:
        yield
    finally:
        _holders -= 1
        if _holders == 0:
            young, middle, _full = gc.get_threshold()
            gc.set_threshold(young, middle, _threshold)
