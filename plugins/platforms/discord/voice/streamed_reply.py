"""A Discord call reply spoken as it synthesizes (``base_auto_tts.speak_streamed``).

The reply's sentence clips queue on one mixer speech stream, upstream's ``StreamSpeechChild`` in its
``hold_gaps`` mode: the first clip plays as soon as it decodes, each later one joins gaplessly
behind it, and the wait for a clip still synthesizing stays part of the same utterance. A progress
line still playing finishes first (bounded); lines not yet started are dropped.
:class:`MixerSpeech` is that stream's handle (also used for spoken progress lines, ``progress_lines``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)


class MixerSpeech:
    """One utterance on a call's mixer: grows clip by clip, plays silence while it waits on the
    next, and ends once closed and drained, aborted, stopped (``stop_speech``) or left."""

    def __init__(self, mixer: Any, child: Any, bytes_per_second: int):
        self._mixer, self._child, self._bytes_per_second = mixer, child, bytes_per_second

    @classmethod
    def open(cls, voice_mixer: Any, mixer: Any, pcm: bytes, *, gain: float,
             name: str = "reply-speech") -> Optional[MixerSpeech]:
        """Start speaking ``pcm`` on ``mixer``; None when there is nothing to play or the mixer
        already closed. ``voice_mixer`` is the module the adapter's mixer came from."""
        if not pcm:
            return None
        child = voice_mixer.StreamSpeechChild(name, gain=gain, hold_gaps=True)
        child.feed(pcm)
        mixer.attach_speech_stream(child)
        if not mixer.speech_attached(child):
            return None
        return cls(mixer, child, voice_mixer.BYTES_PER_MS * 1000)

    def append(self, pcm: bytes) -> bool:
        """Queue ``pcm`` after what is queued; False once nothing more will play (the caller stops
        producing)."""
        if not self._mixer.speech_attached(self._child):
            return False
        self._child.feed(pcm)
        return True

    def close(self) -> None:
        """No more clips: play out what is queued, then end."""
        self._child.end()

    def abort(self) -> None:
        """Drop everything not yet played and end now (idempotent)."""
        self._mixer.detach_speech_stream(self._child)

    @property
    def done(self) -> bool:
        """The mixer let go of it: drained after :meth:`close` (dropped on the same read that
        releases the duck), aborted, stopped or left."""
        return not self._mixer.speech_attached(self._child)

    @property
    def starved(self) -> bool:
        """Open and playing silence: less than one frame queued (a held sub-frame tail included)."""
        return self._child.starved

    def remaining_seconds(self) -> float:
        return self._child.buffered_bytes / self._bytes_per_second


async def close_clip_source(clips: AsyncIterator[str]) -> None:
    """Close the producer now, so it stops synthesizing clips nobody will hear."""
    aclose = getattr(clips, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(Exception):  # health: allow BLE001 -- a producer's own cleanup error must not end the reply
            await aclose()


async def _next_clip(adapter: Any, clips: AsyncIterator[str], speech: Optional[MixerSpeech]) -> Optional[str]:
    """The next clip path, or None: no more clips, the reply ended (call left, ``stop_speech``) or
    it sat silent ``STREAMED_TTS_STALL_SECONDS`` on a stalled synthesis. Watches the reply while it
    waits, so leaving the call never waits out a slow provider request."""
    async def pull():
        return await anext(clips, None)

    nxt = asyncio.ensure_future(pull())
    silent_since = None
    try:
        while True:
            done, _pending = await asyncio.wait({nxt}, timeout=0.05)
            if done:
                return nxt.result()
            if speech is None:
                continue
            if speech.done:
                return None
            if not speech.starved:
                silent_since = None
            elif silent_since is None:
                silent_since = time.monotonic()
            elif time.monotonic() - silent_since > adapter.STREAMED_TTS_STALL_SECONDS:
                logger.warning("[%s] Streamed TTS: the next clip stalled for %.0fs; ending the reply there",
                               adapter.name, adapter.STREAMED_TTS_STALL_SECONDS)
                return None
    finally:
        if not nxt.done():
            nxt.cancel()
            await asyncio.wait({nxt})  # settle before the producer is closed


async def _wait_drained(adapter: Any, speech: MixerSpeech, guild_id: int, mixer: Any) -> None:
    """Same bound as a whole-file reply: the configured floor or what is left plus padding."""
    limit = max(float(adapter._playback_timeout_limit()),
                speech.remaining_seconds() + float(adapter.PLAYBACK_TIMEOUT_PADDING))
    wait_start = time.monotonic()
    while not speech.done:
        if time.monotonic() - wait_start > limit:
            logger.warning("[%s] Streamed speech playback timed out after %.1fs (guild=%d)",
                           adapter.name, limit, guild_id)
            speech.abort()
            break
        await asyncio.sleep(0.05)
    if getattr(mixer, "closed", False):
        logger.info("Streamed speech ended early: the mixer closed (voice left or player stopped; guild=%d)",
                    guild_id)


async def play_clips(adapter: Any, voice_mixer: Any, guild_id: int, mixer: Any,
                     clips: AsyncIterator[str]) -> bool:
    """Speak ``clips`` (ordered audio files) on ``mixer`` and return once everything queued has
    played; True when a clip played. The receiver is paused throughout (the call's speakers would
    feed the reply back as a new turn) and the inactivity timer is held. A cancelled caller drops
    the unplayed rest; the clip files stay the caller's to delete."""
    gain = float(adapter._voice_fx_cfg.get("speech_gain", 1.0))
    receiver = adapter._voice_receivers.get(guild_id)
    speech, played = None, 0
    adapter._cancel_voice_timeout(guild_id)
    if receiver:
        receiver.pause()
    try:
        await adapter.voice_progress_lines.yield_to_reply(guild_id)
        while (path := await _next_clip(adapter, clips, speech)) is not None:
            pcm = await asyncio.to_thread(voice_mixer.decode_to_pcm, path)
            if not pcm:
                logger.warning("[%s] Streamed TTS clip did not decode; ending the reply after %d clips",
                               adapter.name, played)
                break
            if speech is None:
                if adapter._voice_mixers.get(guild_id) is not mixer:
                    break  # the call changed while the first clip synthesized
                speech = MixerSpeech.open(voice_mixer, mixer, adapter._lead_silence_bytes() + pcm, gain=gain)
                if speech is None:
                    break
                logger.info("[%s] Playing TTS in voice channel (guild=%d, streamed)", adapter.name, guild_id)
            elif not speech.append(pcm):
                break  # stopped or left the call: nothing more will play
            played += 1
        await close_clip_source(clips)
        if speech is not None:
            speech.close()
            await _wait_drained(adapter, speech, guild_id, mixer)
        return played > 0
    finally:
        if speech is not None and not speech.done:
            speech.abort()  # cancelled or stalled mid-reply: drop the unplayed rest
        await close_clip_source(clips)
        if receiver:
            receiver.resume()
        adapter._reset_voice_timeout(guild_id)
