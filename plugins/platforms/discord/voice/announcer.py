"""Results announced in a Discord call: a finished background worker's reply waits for a pause.

``gateway/run_voice.py`` hands a reply to an internal turn (a background result, not an answer to
what someone just said) to :meth:`VoiceAnnouncer.announce` instead of playing it at once. It queues
in the call's :class:`~gateway.call_policy.announcements.AnnouncementQueue`; once the bot is silent
and nobody has talked for a moment (the progress lines' check, held a little longer), a short cue
plays and the result is spoken, under the call's mic guard like every other bot utterance (talking
over it stops it). ``announce`` returns once the result starts playing, or after
``START_WAIT_SECONDS`` while the call stays busy, so the caller posts the text and attachment as the
speech starts without the turn holding the session for long. A reply to someone's turn that starts
while an announcement plays lets it finish (bounded), as it does a progress line. When the call ends,
everything still waiting is released at once, so its text posts immediately and no audio is sent.

A request the call took and no reply has answered yet holds results too (``CallRequests``): the
adapter reports each utterance taken (:meth:`VoiceAnnouncer.heard`), the gateway each one it got a
transcript for (:meth:`VoiceAnnouncer.taken`), and the delivery ledger each reply that ended
(:meth:`VoiceAnnouncer.answered`); a streamed reply still being written counts as the bot speaking.

A background task's one check-in ("Still working on that in the background.",
``gateway/call_policy/task_check_ins.py``) queues the same way (:meth:`VoiceAnnouncer.check_in`),
with no chime and a longer quiet, and is dropped if its task finished before it could play.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from gateway.call_policy.announcements import AnnouncementQueue, CallRequests
from gateway.call_policy.task_check_ins import CHECK_IN_QUIET_SECONDS
from plugins.platforms.discord.voice.delivery import REPLY, record_spoken
from plugins.platforms.discord.voice.streamed_reply import TALKED_OVER, MixerSpeech

logger = logging.getLogger(__name__)

TICK_SECONDS = 0.05
_RATE = 48000  # the mixer's PCM: 48 kHz, stereo, 16-bit


@dataclass
class _Result:
    pcm: bytes
    speaker: Optional[str]
    started: asyncio.Future  # True once it plays; False when it never will (the call ended)
    cue: bool = True
    still_wanted: Optional[Callable[[], bool]] = None  # asked as it is about to play


@dataclass
class _CallAnnouncements:
    queue: AnnouncementQueue[_Result]
    offers: bool
    check_ins: bool = True
    requests: CallRequests = field(default_factory=CallRequests)
    task: Optional[asyncio.Task] = None
    playing: Optional[MixerSpeech] = None


@functools.cache
def cue_pcm() -> bytes:
    """A soft two-note chime (about 0.3 s, ending in silence) ahead of an announcement."""
    frames = bytearray()
    for freq, seconds in ((660.0, 0.09), (880.0, 0.12)):
        n = int(_RATE * seconds)
        for i in range(n):
            fade = min(1.0, i / 240, (n - i) / 240)  # 5 ms ramps: no clicks
            sample = int(6000 * fade * math.sin(2 * math.pi * freq * i / _RATE))
            frames += struct.pack("<hh", sample, sample)
    return bytes(frames) + b"\x00" * (_RATE * 4 * 12 // 100)  # 120 ms before the words


def _release(guild_id: int, call: _CallAnnouncements) -> int:
    """The call is ending: every waiting result is let go unplayed, so its text posts now."""
    waiting = call.queue.drain()
    for result in waiting:
        if not result.started.done():
            result.started.set_result(False)
    if waiting:
        logger.info("Voice call ended with %d announcement(s) waiting; they stay text only (guild=%d)",
                    len(waiting), guild_id)
    return len(waiting)


class VoiceAnnouncer:
    """One adapter's announcement queues, one per guild call."""

    # How long ``announce`` holds the caller (and its text) while the call is busy.
    START_WAIT_SECONDS = 3.0
    # How long a starting reply lets an announcement that is mid-sentence finish before cutting it.
    YIELD_SECONDS = 4.0

    def __init__(self, adapter: Any, voice_mixer: Callable[[], Any]):
        self._adapter, self._voice_mixer = adapter, voice_mixer
        self._calls: dict[int, _CallAnnouncements] = {}

    def join(self, guild_id: int, enabled: bool, offers: bool = True, check_ins: bool = True) -> None:
        """The bot joined a call: hold results for its pauses (``discord.voice_announcements``),
        offer them while the conversation is active (``discord.voice_announcement_offers``) and
        speak long tasks' check-ins (``discord.voice_task_check_ins``)."""
        self.forget(guild_id)
        if enabled:
            self._calls[guild_id] = _CallAnnouncements(AnnouncementQueue(), offers, check_ins)

    def checks_in(self, guild_id: int) -> bool:
        """True when this call speaks background tasks' check-ins."""
        call = self._calls.get(guild_id)
        return call is not None and call.check_ins and self._adapter._voice_mixers.get(guild_id) is not None

    def check_in(self, guild_id: int, pcm: bytes, still_wanted: Callable[[], bool]) -> bool:
        """Queue a task's check-in for a longer pause, with no chime; it is dropped if
        ``still_wanted()`` is false when its turn comes. False when this call speaks none."""
        call = self._calls.get(guild_id)
        if call is None or not self.checks_in(guild_id):
            return False
        started = asyncio.get_running_loop().create_future()
        call.queue.add(_Result(pcm, None, started, cue=False, still_wanted=still_wanted), CHECK_IN_QUIET_SECONDS)
        logger.info("Voice task check-in waiting for a pause in the call (guild=%d)", guild_id)
        if call.task is None or call.task.done():
            call.task = asyncio.ensure_future(self._run(guild_id, call))
        return True

    def heard(self, guild_id: int) -> None:
        """The call took an utterance: results wait while it is transcribed."""
        if (call := self._calls.get(guild_id)) is not None:
            call.requests.heard(time.monotonic())

    def taken(self, guild_id: int) -> None:
        """The gateway has that utterance's transcript: results wait until a reply answers it."""
        if (call := self._calls.get(guild_id)) is not None:
            call.requests.taken(time.monotonic())

    def answered(self, guild_id: int, heard_seconds: Optional[float]) -> None:
        """A reply ended after ``heard_seconds`` audible: it answered what was said before it began."""
        if (call := self._calls.get(guild_id)) is not None:
            call.requests.answered(time.monotonic() - (heard_seconds or 0.0))

    def offers_results(self, guild_id: int) -> bool:
        """True when a result arriving now should be offered in one line, not read: offers are on
        for this call and someone spoke recently."""
        call = self._calls.get(guild_id)
        return call is not None and call.offers and call.requests.active(time.monotonic())

    def forget(self, guild_id: int) -> int:
        """The call ended: release every waiting result (its text posts now, no audio). Returns
        how many were waiting."""
        call = self._calls.pop(guild_id, None)
        if call is None:
            return 0
        if call.task is not None:
            call.task.cancel()
        if call.playing is not None:
            call.playing.abort()
        return _release(guild_id, call)

    async def announce(self, guild_id: int, audio_paths: list[str], speaker: Optional[str]) -> bool:
        """Queue a background result's audio for the call's next pause. False when this call does
        not hold results (switched off, no mixer) or the audio does not decode: the caller plays it
        at once, as before. True once it started playing, the call ended, or the bounded wait for
        a pause ran out; the audio files are no longer needed either way."""
        call = self._calls.get(guild_id)
        mixer = self._adapter._voice_mixers.get(guild_id)
        if call is None or mixer is None:
            return False
        if getattr(mixer, "closed", False):
            return True  # the bot is leaving the call: the text posts alone
        decode = self._voice_mixer().decode_to_pcm
        pcms = [await asyncio.to_thread(decode, path) for path in audio_paths]
        if not pcms or not all(pcms) or self._calls.get(guild_id) is not call:
            return False
        result = _Result(b"".join(pcms), speaker, asyncio.get_running_loop().create_future())
        call.queue.add(result)
        logger.info("Voice announcement waiting for a pause in the call (guild=%d, %d waiting)",
                    guild_id, len(call.queue))
        if call.task is None or call.task.done():
            call.task = asyncio.ensure_future(self._run(guild_id, call))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(result.started), self.START_WAIT_SECONDS)
        return True

    async def yield_to_reply(self, guild_id: int) -> None:
        """A reply is about to play: let an announcement mid-sentence finish (bounded), never layer."""
        call = self._calls.get(guild_id)
        speech = call.playing if call is not None else None
        if speech is None:
            return
        deadline = time.monotonic() + self.YIELD_SECONDS
        while not speech.done and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        speech.abort()

    async def _run(self, guild_id: int, call: _CallAnnouncements) -> None:
        adapter = self._adapter
        while len(call.queue):
            mixer = adapter._voice_mixers.get(guild_id)
            if mixer is None or getattr(mixer, "closed", False) or self._calls.get(guild_id) is not call:
                _release(guild_id, call)  # the bot is leaving: their text posts now
                return
            receiver, now = adapter._voice_receivers.get(guild_id), time.monotonic()
            result = call.queue.next_ready(
                now, bot_speaking=mixer.speech_active or adapter.voice_streamed_speech.writing(guild_id),
                someone_talking=receiver is not None and receiver.someone_speaking(),
                awaiting_reply=call.requests.awaiting_reply(now))
            if result is None:
                await asyncio.sleep(TICK_SECONDS)
                continue
            if result.still_wanted is not None and not result.still_wanted():
                result.started.set_result(False)  # its task finished meanwhile: nothing to say
                continue
            await self._play(guild_id, call, mixer, result)

    async def _play(self, guild_id: int, call: _CallAnnouncements, mixer: Any, result: _Result) -> None:
        adapter = self._adapter
        speech: Optional[MixerSpeech] = None
        async with adapter.voice_mic_guard.bot_speaking(guild_id, lambda: speech is not None and speech.abort()) as hold:
            cue = cue_pcm() if result.cue else b""
            speech = MixerSpeech.open(self._voice_mixer(), mixer, adapter._lead_silence_bytes() + cue + result.pcm,
                                      gain=float(adapter._voice_fx_cfg.get("speech_gain", 1.0)), name="announcement")
            if speech is None:
                if not result.started.done():
                    result.started.set_result(False)
                return
            speech.close()
            call.playing = speech
            adapter._cancel_voice_timeout(guild_id)
            logger.info("Playing voice announcement (guild=%d)", guild_id)
            if not result.started.done():
                result.started.set_result(True)
            limit = time.monotonic() + speech.remaining_seconds() + float(adapter.PLAYBACK_TIMEOUT_PADDING)
            try:
                while not speech.done and time.monotonic() < limit:
                    await asyncio.sleep(0.05)
            finally:
                speech.abort()  # a no-op once it played out
                call.playing = None
        cut, heard, total = speech.delivery()
        record_spoken(adapter, guild_id, REPLY, "", cut, heard, total if cut else None,
                      reason=TALKED_OVER if hold.stopped else "stopped or interrupted", speaker=result.speaker)
        adapter._reset_voice_timeout(guild_id)
