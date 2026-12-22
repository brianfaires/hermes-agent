"""Task check-ins: one short spoken line for a background task still running a while into a call.

A long delegation left the call silent about it for minutes ("Is the LED research still going?").
:class:`TaskCheckIns` says which running tasks are owed their one check-in: each task once, once it
has run ``after_seconds``. The line is spoken like a background result, at a pause in the call
(``announcements.py``), held for a longer stretch of quiet and with no chime.
"""

from __future__ import annotations

from collections.abc import Mapping

# A task is owed its check-in once it has run this long.
CHECK_IN_AFTER_SECONDS = 60.0
# The call must have been quiet this long before a check-in is spoken.
CHECK_IN_QUIET_SECONDS = 3.0


class TaskCheckIns:
    def __init__(self, after_seconds: float = CHECK_IN_AFTER_SECONDS):
        self.after_seconds = after_seconds
        self._owed_once: set[str] = set()

    def due(self, running: Mapping[str, float], now: float) -> list[str]:
        """``running`` maps each task still running to when it started. The tasks owed a check-in
        now, oldest first; each is returned once."""
        self._owed_once &= set(running)  # a finished task is never asked about again
        due = sorted((tid for tid, started in running.items()
                      if tid not in self._owed_once and now - started >= self.after_seconds),
                     key=lambda tid: running[tid])
        self._owed_once.update(due)
        return due


def check_in_line(count: int) -> str:
    """The spoken check-in for ``count`` tasks owed one at the same moment."""
    if count == 1:
        return "Still working on that in the background."
    return f"Still working on {count} things in the background."
