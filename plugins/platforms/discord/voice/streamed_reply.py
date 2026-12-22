"""A Discord call reply spoken as it synthesizes (``gateway/voice_reply.py``).

The reply's sentence clips queue on one mixer speech stream, upstream's ``StreamSpeechChild`` in its
``hold_gaps`` mode: the first clip plays as soon as it decodes, each later one joins gaplessly
behind it, and the wait for a clip still synthesizing stays part of the same utterance. A progress
line still playing finishes first (bounded); lines not yet started are dropped.
:class:`MixerSpeech` is that stream's handle (also used for spoken progress lines, ``progress_lines``).
How much of the reply the call heard goes to the delivery ledger (``delivery``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, AsyncIterator, Callable, Optional

from plugins.platforms.discord.voice.delivery import REPLY, current_reply_speaker, record_spoken

logger = logging.getLogger(__name__)

# Why a spoken item stopped early when someone in the call talked over it (barge-in).
TALKED_OVER = "someone started talking over it"


class MixerSpeech:
    """One utterance on a call's mixer: grows clip by clip, plays silence while it waits on the
    next, and ends once closed and drained, aborted, stopped (``stop_speech``) or left."""

    def __init__(self, mixer: Any, child: Any, bytes_per_second: int, pcm: bytes):
        self._mixer, self._child, self._bytes_per_second = mixer, child, bytes_per_second
        self._fed = len(pcm)
        self._lead = len(pcm) - len(pcm.lstrip(b"\x00"))  # silence at its front (the lead silence)
        self._closed = False
        self._unplayed_at_abort: Optional[int] = None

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
        return cls(mixer, child, voice_mixer.BYTES_PER_MS * 1000, pcm)

    def append(self, pcm: bytes) -> bool:
        """Queue ``pcm`` after what is queued; False once nothing more will play (the caller stops
        producing)."""
        if not self._mixer.speech_attached(self._child):
            return False
        self._child.feed(pcm)
        self._fed += len(pcm)
        return True

    def close(self) -> None:
        """No more clips: play out what is queued, then end."""
        self._closed = not self.done  # stopped before its last clip arrived: that is a cut
        self._child.end()

    def abort(self) -> None:
        """Drop everything not yet played and end now (idempotent)."""
        if self._unplayed_at_abort is None:
            self._unplayed_at_abort = self._child.buffered_bytes
        self._mixer.detach_speech_stream(self._child)

    def delivery(self) -> tuple[bool, float, float]:
        """``(cut, heard_seconds, total_seconds)`` once it is :attr:`done`: cut when it ended before
        playing out what was queued (aborted, ``stop_speech``, the call left) or before
        :meth:`close`. Silence at its front (lead silence, the mixer's gap) is not counted."""
        unplayed = self._child.buffered_bytes if self._unplayed_at_abort is None else self._unplayed_at_abort
        bps = self._bytes_per_second
        return (unplayed > 0 or not self._closed, max(0, self._fed - unplayed - self._lead) / bps,
                max(0, self._fed - self._lead) / bps)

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


async def _next_clip(adapter: Any, clips: AsyncIterator[str], speech: Optional[MixerSpeech],
                     ended: list[str]) -> Optional[str]:
    """The next clip path, or None: no more clips, the reply ended (call left, ``stop_speech``) or
    it sat silent ``STREAMED_TTS_STALL_SECONDS`` on a stalled synthesis (noted in ``ended``).
    Watches the reply while it waits, so leaving the call never waits out a slow provider request."""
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
                ended.append("a later part stalled")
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


def _record_reply(adapter: Any, guild_id: int, speech: MixerSpeech, ended: list[str], *,
                  talked_over: bool = False) -> None:
    """How much of the reply the call heard, for the person it answers. A producer that gave up
    partway leaves no full length to compare against."""
    cut, heard, total = speech.delivery()
    reason = "stopped or interrupted" if cut else ended[0] if ended else ""
    record_spoken(adapter, guild_id, REPLY, "", cut or bool(ended), heard, total if cut else None,
                  reason=TALKED_OVER if cut and talked_over else reason, speaker=current_reply_speaker())


async def play_clips(adapter: Any, voice_mixer: Any, guild_id: int, mixer: Any,
                     clips: AsyncIterator[str], complete: Optional[Callable[[], bool]] = None) -> bool:
    """Speak ``clips`` (ordered audio files) on ``mixer`` and return once everything queued has
    played; True when a clip played. The call's mic guard is held throughout (paused in speaker
    mode, where the call's speakers would feed the reply back as a new turn; else talking over the
    reply stops it) and the inactivity timer is held. A cancelled caller drops the unplayed rest;
    the clip files stay the caller's to delete. ``complete`` (the producer's word that every clip
    arrived) tells a reply that played out from one whose producer gave up partway, for the
    delivery ledger."""
    gain = float(adapter._voice_fx_cfg.get("speech_gain", 1.0))
    speech, played = None, 0
    ended: list[str] = []  # why the reply ended before its last clip, when it did
    adapter._cancel_voice_timeout(guild_id)
    guard = contextlib.AsyncExitStack()
    hold = await guard.enter_async_context(
        adapter.voice_mic_guard.bot_speaking(guild_id, lambda: speech is not None and speech.abort()))
    try:
        await adapter.voice_progress_lines.yield_to_reply(guild_id)
        while (path := await _next_clip(adapter, clips, speech, ended)) is not None:
            if hold.stopped:
                break  # talked over before it began
            pcm = await asyncio.to_thread(voice_mixer.decode_to_pcm, path)
            if not pcm:
                logger.warning("[%s] Streamed TTS clip did not decode; ending the reply after %d clips",
                               adapter.name, played)
                ended.append("a later part could not be played")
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
        else:  # the clip source ran out (not a stop, a stall or a failed clip)
            if not ended and complete is not None and not complete():
                ended.append("a later part could not be synthesized")
        await close_clip_source(clips)
        if speech is not None:
            speech.close()
            await _wait_drained(adapter, speech, guild_id, mixer)
            _record_reply(adapter, guild_id, speech, ended, talked_over=hold.stopped)
        return played > 0
    finally:
        if speech is not None and not speech.done:
            speech.abort()  # cancelled or stalled mid-reply: drop the unplayed rest
            _record_reply(adapter, guild_id, speech, ended)
        await close_clip_source(clips)
        await guard.aclose()
        adapter._reset_voice_timeout(guild_id)
