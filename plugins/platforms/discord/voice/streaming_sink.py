"""Speech while the model is still writing: the Discord call's sink for the gateway's streaming TTS.

The gateway's ``StreamingTTSConsumer`` synthesizes each sentence as the model writes it and hands the
PCM to the adapter's streaming-TTS contract (``gateway/platforms/base.py``); the adapter's methods
delegate here.

- **Accept** a stream only for a chat whose call is connected and mixed, with
  ``discord.voice_streamed_speech`` on (read when the bot joins), no Grok Voice session, and 16-bit
  PCM at 24 kHz mono or 48 kHz stereo. Anything else declines and keeps today's path (the whole
  reply synthesized after the model finishes).
- **Write:** the first audio of a segment opens a mixer utterance (``streamed_reply.MixerSpeech``);
  later audio is appended. 24 kHz mono is upsampled to 48 kHz stereo with a carry between chunks.
- **Segments:** where the model stops writing to call a tool, the utterance plays out and ends, and
  the next audio opens a new one once it has (never layered, nor over an earlier reply's), so a long tool call never sits inside
  an open utterance (bed ducked, mic held). An utterance left without audio for
  ``STREAMED_TTS_STALL_SECONDS`` ends there.
- **Finish** returns at once: what is queued plays out in the background. The turn waits on the
  stream until 10 s pass with nothing new to hear (``StreamingTTSConsumer.wait_complete``), so a
  provider slower than playback is never cut off mid-reply. **Abort** drops what has not played.
- **Mic:** each utterance holds the call's mic guard (``mic_guard.py``). Talking over it stops it,
  and the rest of the turn's stream stays silent (the consumer stops synthesizing).

Once the stream ends and its last utterance is done, how much the call heard goes to the delivery
ledger, as for a whole reply.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from array import array
from dataclasses import dataclass, field
from itertools import chain
from typing import Any, Callable, Optional

from gateway.platforms.base import AudioFormat, StreamingTTSHandle
from plugins.platforms.discord.voice.delivery import REPLY, current_reply_speaker, record_spoken
from plugins.platforms.discord.voice.streamed_reply import TALKED_OVER, MixerSpeech

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.05


def streamed_speech_enabled(discord_cfg: Any) -> bool:
    """``discord.voice_streamed_speech`` (default on); only an explicit false turns it off."""
    raw = discord_cfg.get("voice_streamed_speech", True) if isinstance(discord_cfg, dict) else True
    return str(raw).strip().lower() not in {"false", "0", "no", "off"}


def _accepted(fmt: AudioFormat) -> bool:
    return fmt.sample_width == 2 and (fmt.sample_rate, fmt.channels) in {(24000, 1), (48000, 2)}


class Upsampler:
    """16-bit 24 kHz mono to 48 kHz stereo, linear: each sample is preceded by the midpoint from the
    one before it, and both go to left and right. The last sample (and an odd byte, when a chunk
    splits a sample) carries into the next chunk, so chunk boundaries are seamless."""

    def __init__(self) -> None:
        self._odd = b""
        self._prev: Optional[int] = None

    def feed(self, pcm: bytes) -> bytes:
        data = self._odd + pcm
        usable = len(data) - len(data) % 2
        self._odd = data[usable:]
        if not usable:
            return b""
        src = array("h", data[:usable])
        if sys.byteorder == "big":
            src.byteswap()
        prev = src[0] if self._prev is None else self._prev
        self._prev = src[-1]
        mids = array("h", [(a + b) >> 1 for a, b in zip(chain((prev,), src), src)])
        out = array("h", bytes(len(src) * 8))
        out[0::4] = out[1::4] = mids
        out[2::4] = out[3::4] = src
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()


class LiveLine:
    """One spoken line (``gateway/voice_line_stream.py``) fed to its utterance while it is still being
    synthesized."""

    def __init__(self, stream: Any, stall_seconds: float):
        self._stream, self._stall_seconds = stream, stall_seconds
        self._upsampler = Upsampler() if stream.audio_format.sample_rate == 24000 else None
        self._starved_since: Optional[float] = None
        self.closed = False  # nothing more to feed: the utterance plays out
        self.cut_reason: Optional[str] = None  # why the end of the line will never play

    def pcm(self) -> bytes:
        """What arrived since the last call, as the mixer plays it."""
        pcm = self._stream.take()
        return self._upsampler.feed(pcm) if self._upsampler is not None else pcm

    async def feed(self, speech: MixerSpeech) -> None:
        """Hand over what arrived, close ``speech`` once that was all of it (or the rest is not
        coming), else wait for more."""
        if pcm := self.pcm():
            speech.append(pcm)
        now = time.monotonic()
        self._starved_since = (self._starved_since or now) if speech.starved else None
        if self._stream.ended:
            self.cut_reason = "a later part could not be synthesized" if self._stream.failed else None
        elif self._starved_since is not None and now - self._starved_since > self._stall_seconds:
            self.cut_reason = "a later part stalled"
        else:
            await self._stream.wait(_POLL_SECONDS)
            return
        self.closed = True
        speech.close()

    def delivery(self, speech: MixerSpeech) -> tuple[bool, float, Optional[float]]:
        """``speech.delivery()``, cut with no full length when the rest of the line never came."""
        cut, heard, total = speech.delivery()
        return (cut, heard, total) if self.closed and self.cut_reason is None else (True, heard, None)


@dataclass(eq=False)
class CallStream(StreamingTTSHandle):
    """One turn's streamed speech in a call: the open utterance, every one it opened, and how it ended."""

    guild_id: int = 0
    mixer: Any = None
    speaker: Optional[str] = None
    upsampler: Optional[Upsampler] = None
    speech: Optional[MixerSpeech] = None  # the utterance audio is appended to now
    utterances: list = field(default_factory=list)  # (MixerSpeech, its playing task)
    talked_over: bool = False
    stalled: bool = False
    settled: Optional[asyncio.Task] = None

    def pcm(self, chunk: bytes) -> bytes:
        return self.upsampler.feed(chunk) if self.upsampler is not None else chunk


class StreamedSpeech:
    """One adapter's streamed speech, per guild call."""

    def __init__(self, adapter: Any):
        self._adapter = adapter
        self._enabled: dict[int, bool] = {}
        self._streams: list[CallStream] = []  # begun and not yet settled

    def join(self, guild_id: int, discord_cfg: Any) -> None:
        """The bot joined a call: fix whether replies stream there for the call's lifetime."""
        self._enabled[guild_id] = streamed_speech_enabled(discord_cfg)

    def forget(self, guild_id: int) -> None:
        self._enabled.pop(guild_id, None)

    def _guild_for(self, chat_id: str) -> Optional[int]:
        adapter = self._adapter
        gid = adapter._streaming_voice_guild(chat_id)
        if gid is None or not self._enabled.get(gid) or adapter.voice_realtime_session(gid) is not None:
            return None
        return gid

    def supports(self, chat_id: str, audio_format: AudioFormat) -> bool:
        return _accepted(audio_format) and self._guild_for(chat_id) is not None

    def speaking(self, guild_id: int) -> bool:
        """True while a streamed utterance is playing in the call (the tool-call ack waits it out)."""
        return any(not speech.done for s in self._streams if s.guild_id == guild_id for speech, _ in s.utterances)

    def writing(self, guild_id: int) -> bool:
        """True from a streamed reply's start until it settles, the quiet stretches between its
        utterances (a tool call mid-reply) included."""
        return any(s.guild_id == guild_id for s in self._streams)

    async def wait_turn(self, guild_id: int, stopped: Callable[[], bool] = lambda: False) -> None:
        """Until no streamed utterance is playing in the call (or ``stopped``), so two never layer. A
        stream returns while its audio still plays, so the next reply can be ready before it ends."""
        while not stopped() and (playing := {task for s in self._streams if s.guild_id == guild_id
                                             for _speech, task in s.utterances if not task.done()}):
            await asyncio.wait(playing, timeout=_POLL_SECONDS)

    async def begin(self, chat_id: str, audio_format: AudioFormat) -> Optional[CallStream]:
        gid = self._guild_for(chat_id)
        if gid is None or not _accepted(audio_format):
            return None
        adapter = self._adapter
        mixer = adapter._voice_mixers.get(gid)
        await adapter.yield_voice_to_reply(gid)
        adapter._cancel_voice_timeout(gid)
        stream = CallStream(chat_id=chat_id, audio_format=audio_format, guild_id=gid, mixer=mixer,
                            speaker=current_reply_speaker(),
                            upsampler=Upsampler() if audio_format.sample_rate == 24000 else None)
        self._streams.append(stream)
        logger.info("[%s] Speaking the reply in the voice channel as it is written (guild=%d)", adapter.name, gid)
        return stream

    async def write(self, stream: CallStream, chunk: bytes) -> None:
        if stream.aborted or stream.talked_over:
            return
        pcm = stream.pcm(chunk)
        if not pcm:
            return
        if stream.speech is not None:
            if stream.speech.append(pcm):
                return
            self._silence(stream)  # stopped or the call left: nothing more will play
            return
        # This turn's last segment or an earlier reply may still be playing out. Waited for here, not in
        # ``begin``: only a write in flight keeps ``StreamingTTSConsumer.wait_complete`` from giving up.
        await self.wait_turn(stream.guild_id, lambda: stream.aborted or stream.talked_over)
        if stream.aborted or stream.talked_over:
            return
        self._open_utterance(stream, pcm)

    def _open_utterance(self, stream: CallStream, pcm: bytes) -> None:
        adapter = self._adapter
        speech = None
        if adapter._voice_mixers.get(stream.guild_id) is stream.mixer:  # else the call changed
            speech = MixerSpeech.open(adapter._mixer_module(), stream.mixer, adapter._lead_silence_bytes() + pcm,
                                      gain=float(adapter._voice_fx_cfg.get("speech_gain", 1.0)),
                                      name="streamed-speech")
        if speech is None:
            self._silence(stream)
            return
        stream.speech = speech
        stream.utterances.append((speech, asyncio.ensure_future(self._play(stream, speech))))

    def _silence(self, stream: CallStream) -> None:
        """Nothing more of this stream will play: the consumer stops synthesizing it."""
        stream.aborted = True
        stream.speech = None

    async def _play(self, stream: CallStream, speech: MixerSpeech) -> None:
        """Hold the call's mic while ``speech`` plays: end it once it starves too long, and bound
        its play-out once closed as a whole reply's is."""
        adapter = self._adapter
        stall = float(adapter.STREAMED_TTS_STALL_SECONDS)
        async with adapter.voice_mic_guard.bot_speaking(stream.guild_id, speech.abort) as hold:
            silent_since = deadline = None
            while not speech.done:
                now = time.monotonic()
                if stream.speech is not speech:  # closed: plays out what is queued
                    deadline = deadline or now + max(float(adapter._playback_timeout_limit()),
                                                      speech.remaining_seconds() + float(adapter.PLAYBACK_TIMEOUT_PADDING))
                    if now > deadline:
                        logger.warning("[%s] Streamed speech playback timed out (guild=%d)", adapter.name, stream.guild_id)
                        speech.abort()
                elif speech.starved:
                    silent_since = silent_since or now
                    if now - silent_since > stall:
                        logger.warning("[%s] Streamed speech had no audio for %.0fs; ending that part (guild=%d)",
                                       adapter.name, stall, stream.guild_id)
                        stream.stalled = True
                        self.end_segment(stream)
                else:
                    silent_since = None
                await asyncio.sleep(_POLL_SECONDS)
            if hold.stopped:
                stream.talked_over = True
                self._silence(stream)

    def end_segment(self, stream: CallStream) -> None:
        """The model paused its text (a tool call): the open utterance plays out and ends."""
        speech, stream.speech = stream.speech, None
        if speech is not None:
            speech.close()

    def finish(self, stream: CallStream) -> None:
        """No more audio: what is queued plays out in the background; returns at once."""
        self.end_segment(stream)
        self._settle_later(stream)

    def abort(self, stream: CallStream) -> None:
        """Drop everything not yet played (idempotent)."""
        stream.aborted = True
        stream.speech = None
        for speech, _task in stream.utterances:
            speech.abort()
        self._settle_later(stream)

    def _settle_later(self, stream: CallStream) -> None:
        if stream.settled is None:
            stream.settled = asyncio.ensure_future(self._settle(stream))

    async def _settle(self, stream: CallStream) -> None:
        """Once every utterance is done: record what the call heard, release the inactivity timer."""
        adapter = self._adapter
        try:
            await asyncio.gather(*(task for _speech, task in stream.utterances), return_exceptions=True)
        finally:
            if stream in self._streams:
                self._streams.remove(stream)
            adapter._reset_voice_timeout(stream.guild_id)
        if not stream.utterances:
            return
        parts = [speech.delivery() for speech, _task in stream.utterances]
        cut = any(part[0] for part in parts)
        heard, total = sum(part[1] for part in parts), sum(part[2] for part in parts)
        reason = TALKED_OVER if stream.talked_over else "stopped or interrupted" if cut else "a later part stalled"
        record_spoken(adapter, stream.guild_id, REPLY, "", cut or stream.stalled, heard, total if cut else None,
                      reason=reason, speaker=stream.speaker)
