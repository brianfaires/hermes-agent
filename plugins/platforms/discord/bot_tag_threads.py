"""The auto-thread a tagged bot handoff opened, shared with its unmentioned continuation chunks.

A bot's long handoff arrives as several Discord messages and only the first carries the tag. The
tagged chunk records its auto-thread per (channel, author) for the continuation window; an
unmentioned chunk from the same bot inside that window joins it, waiting when the thread is still
being created, so the request stays one thread and one session instead of one per chunk.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from plugins.platforms.discord.adapter_authorization import is_automated_message


class BotTagThreads:
    """Per (channel, author) key: the window's deadline and the tagged chunk's thread (a future)."""

    def __init__(self) -> None:
        self._slots: dict[str, tuple[float, asyncio.Future]] = {}

    async def thread_for_message(self, adapter: Any, message: Any) -> tuple[Optional[Any], Optional[Any]]:
        """``(thread, created)`` for a message *adapter* auto-threads: *created* is the thread when this
        message opened it, None when a split bot handoff's unmentioned continuation joined the one its
        tagged chunk opened, so it stays that chunk's session."""
        is_bot = is_automated_message(message)  # webhooks count as bots (#143370)
        thread, reused = await self.thread_for(
            adapter._bot_tag_debounce_key(message) if is_bot else None,
            is_bot and adapter._self_is_explicitly_mentioned(message),
            adapter._bot_tag_window_seconds(), lambda: adapter._auto_create_thread(message))
        return thread, None if reused else thread

    async def thread_for(
        self, key: Optional[str], tagged: bool, window: float, create: Callable[[], Awaitable[Any]],
    ) -> tuple[Optional[Any], bool]:
        """``(thread, reused)`` for a message about to be auto-threaded. *key* is the bot sender's
        debounce key (None for a human), *tagged* whether it mentions us, *create* opens a thread.
        A continuation inside the window reuses the tagged chunk's thread (re-arming the window, as
        each chunk vouches for the next); anything else creates one, and a tagged chunk records it."""
        now = time.monotonic()
        if key and not tagged:
            slot = self._slots.get(key)
            if slot is not None and slot[0] > now:
                try:
                    thread = await asyncio.wait_for(asyncio.shield(slot[1]), timeout=window + 10.0)
                except TimeoutError:
                    thread = None
                if thread is not None:
                    self._slots[key] = (time.monotonic() + window, slot[1])
                    return thread, True
            elif slot is not None:
                self._slots.pop(key, None)
        future: Optional[asyncio.Future] = None
        if key and tagged:
            future = asyncio.get_running_loop().create_future()
            self._slots[key] = (now + window, future)
        thread = None
        try:
            thread = await create()
        finally:
            if future is not None and not future.done():
                future.set_result(thread)  # None when creation failed: waiting chunks open their own
        return thread, False
