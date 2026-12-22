"""Acknowledgement audio kept for the length of a Discord call, so an ack plays without waiting on TTS.

When the bot joins a call (``discord.voice_ack_cache``, default on), every phrase the ack selector
could pick without knowing the model is made ready, two at a time in the background, and kept as
decoded PCM until the call ends: read from its kept file (``voice/ack_files.py``), or synthesized the
first time that voice says it. A phrase first met later (one naming the model, or one asked for
before warming reached it) is synthesized on that first use and kept too; a use while it is still
synthesizing waits on the same request. A failed synthesis is not kept, so the next use tries
again. With the cache off, or outside a call, every ack is synthesized fresh as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncContextManager, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# ``(pcm, why_not)``: decoded audio, or None and the reason it could not be made.
AckPcm = tuple[Optional[bytes], str]

# Synthesis requests in flight at once while warming (providers cap concurrent requests).
WARM_CONCURRENCY = 2


@dataclass
class _CallAcks:
    audio: dict[str, asyncio.Future] = field(default_factory=dict)
    warming: Optional[asyncio.Task] = None


class AckAudio:
    """One adapter's per-call ack audio. ``synthesize(phrase)`` makes one phrase's PCM; ``ready(phrase)``
    does too, from the phrase's kept file when there is one."""

    def __init__(self, synthesize: Callable[[str], Awaitable[AckPcm]], ready: Callable[[str], Awaitable[AckPcm]]):
        self._synthesize, self._ready = synthesize, ready
        self._calls: dict[int, _CallAcks] = {}

    def join(self, guild_id: int, phrases: list[str], scope: Callable[[], AsyncContextManager[Any]]) -> None:
        """Keep ack audio for this call and start synthesizing ``phrases`` under ``scope`` (the
        owning profile's, for TTS credentials)."""
        self.forget(guild_id)
        call = self._calls[guild_id] = _CallAcks()
        if phrases:
            call.warming = asyncio.ensure_future(self._warm(guild_id, call, phrases, scope))

    def forget(self, guild_id: int) -> None:
        call = self._calls.pop(guild_id, None)
        if call is None:
            return
        if call.warming is not None:
            call.warming.cancel()
        for future in call.audio.values():
            future.cancel()

    async def pcm(self, guild_id: int, phrase: str) -> AckPcm:
        """The phrase's audio: kept for this call, else synthesized now (and kept)."""
        call = self._calls.get(guild_id)
        if call is None:
            return await self._synthesize(phrase)
        return await self._kept(call, phrase)

    async def _kept(self, call: _CallAcks, phrase: str) -> AckPcm:
        future = call.audio.get(phrase)
        if future is None:
            future = call.audio[phrase] = asyncio.ensure_future(self._ready(phrase))
        # Shielded: an ack cancelled mid-wait must not cancel audio the next ack will want.
        pcm, why_not = await asyncio.shield(future)
        if pcm is None and call.audio.get(phrase) is future:
            del call.audio[phrase]
        return pcm, why_not

    async def _warm(self, guild_id: int, call: _CallAcks, phrases: list[str],
                    scope: Callable[[], AsyncContextManager[Any]]) -> None:
        gate = asyncio.Semaphore(WARM_CONCURRENCY)

        async def one(phrase: str) -> bool:
            async with gate:
                return (await self._kept(call, phrase))[0] is not None

        async with scope():
            ready = await asyncio.gather(*(one(p) for p in phrases))
        logger.info("Voice acknowledgements ready: %d of %d phrases for this call (guild=%d)",
                    sum(ready), len(phrases), guild_id)


def no_scope() -> AsyncContextManager[Any]:
    return contextlib.nullcontext()
