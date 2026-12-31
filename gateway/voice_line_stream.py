"""One finished line (an approval request, a progress line) as audio that is still being made, so a call
starts hearing it about a second after it is written, however long it is.

Only for a chat whose adapter takes streaming speech (``supports_streaming_tts``) on a provider that
streams it; otherwise, or when the provider fails before any audio, :func:`open_line_stream` gives
None and the caller synthesizes the line as a file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Optional

from gateway.platforms.base import AudioFormat
from gateway.platforms.base_auto_tts import _profile_scope

logger = logging.getLogger(__name__)


class LineStream:
    """Raw PCM in ``audio_format``, taken as it arrives. ``ended`` once no more will; ``failed`` when it
    ended before the whole line was synthesized. Lives on the event loop."""

    def __init__(self) -> None:
        self.audio_format = AudioFormat()
        self.ended = self.failed = False
        self.has_audio = False  # some arrived, taken since or not
        self._chunks: list[bytes] = []
        self._news = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    def take(self) -> bytes:
        """Everything that arrived since the last call."""
        pcm = b"".join(self._chunks)
        self._chunks.clear()
        if not self.ended:
            self._news.clear()
        return pcm

    async def wait(self, timeout: Optional[float] = None) -> None:
        """Until more audio arrives, the stream ends or ``timeout`` passes."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._news.wait(), timeout)

    def stop(self) -> None:
        """Nobody will hear the rest: stop synthesizing it (idempotent)."""
        if self._task is not None:
            self._task.cancel()

    async def _fill(self, adapter: Any, source: Any, line: str) -> None:
        from speech.synthesis.streaming import resolve_streaming_provider
        from tools.tts_tool import _load_tts_config
        self.failed = True  # until the provider has sent all of it
        try:
            async with _profile_scope(adapter, source):  # the provider's key (#145151)
                streamer = resolve_streaming_provider(_load_tts_config())
                if streamer is None:
                    return
                chunks = iter(streamer.stream(line))

                def pull() -> Optional[bytes]:
                    return next(chunks, None)

                while (chunk := await asyncio.to_thread(pull)) is not None:
                    if not chunk:
                        continue
                    if not self.has_audio:  # a provider may learn its rate from the response
                        self.audio_format = AudioFormat(streamer.sample_rate, streamer.channels, streamer.sample_width)
                        if not adapter.supports_streaming_tts(source.chat_id, self.audio_format):
                            return
                    self.has_audio = True
                    self._chunks.append(chunk)
                    self._news.set()
                self.failed = False
        except Exception:
            logger.warning("[%s] Streaming a spoken line failed", adapter.name, exc_info=True)
        finally:
            self.ended = True
            self._news.set()


async def open_line_stream(adapter: Any, source: Any, line: str) -> Optional[LineStream]:
    """``line`` being synthesized, once its first audio is here; None when it cannot be streamed. The
    caller stops it when done with it."""
    supports = getattr(adapter, "supports_streaming_tts", None)
    if not callable(supports) or not supports(source.chat_id, AudioFormat()):
        return None
    stream = LineStream()
    stream._task = asyncio.ensure_future(stream._fill(adapter, source, line))
    try:
        await stream.wait()
    except asyncio.CancelledError:
        stream.stop()
        raise
    return stream if stream.has_audio else None
