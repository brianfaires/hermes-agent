"""Announcements: results that arrive while a call is going on wait for a pause before they are spoken.

A finished background worker's reply used to be spoken the instant it arrived, over whoever was
talking. :class:`AnnouncementQueue` holds such results in arrival order and releases the next one
only once the call has been quiet (the bot silent and nobody talking) for ``quiet_seconds``. The
adapter samples the call on a short tick and plays whatever comes back; when the call ends it takes
everything still waiting (:meth:`AnnouncementQueue.drain`) so each result still reaches the chat.

A silence while someone waits for an answer is not a pause: :class:`CallRequests` says when the call
took an utterance that no reply has answered yet, so a result never cuts in ahead of the answer the
person is waiting for. It also says whether the conversation is active (someone spoke recently), when
a result is offered in one line ("Separately, your rundown is ready. Want it now?") rather than read.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Generic, Optional, TypeVar

T = TypeVar("T")

# How long the call must be quiet before a waiting result is spoken.
QUIET_SECONDS = 0.8
# How long an utterance the call took holds results while it is transcribed: one that turns out to
# be noise never reaches the gateway, which confirms a real request (``CallRequests.taken``).
HEARD_HOLD_SECONDS = 10.0
# How long a request the gateway took holds results when no spoken reply answers it (a text-only or
# silent turn).
TAKEN_HOLD_SECONDS = 90.0
# Someone spoke within this long: the conversation is active, and a result is offered, not read.
ACTIVE_SECONDS = 90.0
_OFFER_MAX_CHARS = 240


class CallRequests:
    """One call's open requests, by monotonic time: utterances heard and taken against the start of
    the latest reply that finished. A reply answers what was said before it started; talking over
    it leaves the new request open."""

    def __init__(self) -> None:
        self._heard: Optional[float] = None
        self._taken: Optional[float] = None
        self._answered = float("-inf")

    def heard(self, now: float) -> None:
        """The call took an utterance from someone allowed to talk to the bot."""
        self._heard = now

    def taken(self, now: float) -> None:
        """The gateway has its transcript: a real request, held until a reply answers it."""
        self._taken = now

    def answered(self, started_at: float) -> None:
        """A reply that started at ``started_at`` finished or was cut."""
        self._answered = max(self._answered, started_at)

    def awaiting_reply(self, now: float) -> bool:
        taken, heard = self._taken, self._heard
        if taken is not None and taken > self._answered and now - taken < TAKEN_HOLD_SECONDS:
            return True
        return heard is not None and heard > self._answered and now - heard < HEARD_HOLD_SECONDS

    def active(self, now: float) -> bool:
        return self._heard is not None and now - self._heard < ACTIVE_SECONDS


def offer_line(text: str) -> str:
    """The spoken part of an offered result: its first paragraph, cut to two sentences."""
    first = next((p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()), "")
    sentences = re.findall(r"[^.!?]+[.!?]+(?:\s|$)|[^.!?]+$", first)
    line = "".join(sentences[:2]).strip() or first
    return line if len(line) <= _OFFER_MAX_CHARS else line[:_OFFER_MAX_CHARS].rsplit(" ", 1)[0] + "..."


class AnnouncementQueue(Generic[T]):
    def __init__(self, quiet_seconds: float = QUIET_SECONDS):
        self.quiet_seconds = quiet_seconds
        self._waiting: deque[tuple[T, float]] = deque()
        self._quiet_since: Optional[float] = None

    def __len__(self) -> int:
        return len(self._waiting)

    def add(self, item: T, quiet_seconds: Optional[float] = None) -> None:
        """Queue ``item``; it waits for ``quiet_seconds`` of quiet (default: the queue's)."""
        self._waiting.append((item, self.quiet_seconds if quiet_seconds is None else quiet_seconds))

    def next_ready(self, now: float, *, bot_speaking: bool, someone_talking: bool,
                   awaiting_reply: bool = False) -> Optional[T]:
        """The next result to speak now, or None: nothing waits, or the call has not been quiet
        long enough. Someone waiting for an answer (``awaiting_reply``) is not quiet. A result
        handed out restarts the quiet clock, so the next one waits for the pause after it."""
        if bot_speaking or someone_talking or awaiting_reply:
            self._quiet_since = None
            return None
        if self._quiet_since is None:
            self._quiet_since = now
        if not self._waiting or round(now - self._quiet_since, 6) < self._waiting[0][1]:
            return None
        self._quiet_since = None
        return self._waiting.popleft()[0]

    def drain(self) -> list[T]:
        """Everything still waiting, oldest first; the queue is left empty."""
        items = [item for item, _quiet in self._waiting]
        self._waiting.clear()
        return items
