"""Announcements: results that arrive while a call is going on wait for a pause before they are spoken.

A finished background worker's reply used to be spoken the instant it arrived, over whoever was
talking. :class:`AnnouncementQueue` holds such results in arrival order and releases the next one
only once the call has been quiet (the bot silent and nobody talking) for ``quiet_seconds``. The
adapter samples the call on a short tick and plays whatever comes back; when the call ends it takes
everything still waiting (:meth:`AnnouncementQueue.drain`) so each result still reaches the chat.
"""

from __future__ import annotations

from collections import deque
from typing import Generic, Optional, TypeVar

T = TypeVar("T")

# How long the call must be quiet before a waiting result is spoken.
QUIET_SECONDS = 0.8


class AnnouncementQueue(Generic[T]):
    def __init__(self, quiet_seconds: float = QUIET_SECONDS):
        self.quiet_seconds = quiet_seconds
        self._waiting: deque[T] = deque()
        self._quiet_since: Optional[float] = None

    def __len__(self) -> int:
        return len(self._waiting)

    def add(self, item: T) -> None:
        self._waiting.append(item)

    def next_ready(self, now: float, *, bot_speaking: bool, someone_talking: bool) -> Optional[T]:
        """The next result to speak now, or None: nothing waits, or the call has not been quiet
        long enough. A result handed out restarts the quiet clock, so the next one waits for the
        pause after it."""
        if bot_speaking or someone_talking:
            self._quiet_since = None
            return None
        if self._quiet_since is None:
            self._quiet_since = now
        if not self._waiting or round(now - self._quiet_since, 6) < self.quiet_seconds:
            return None
        self._quiet_since = None
        return self._waiting.popleft()

    def drain(self) -> list[T]:
        """Everything still waiting, oldest first; the queue is left empty."""
        items = list(self._waiting)
        self._waiting.clear()
        return items
