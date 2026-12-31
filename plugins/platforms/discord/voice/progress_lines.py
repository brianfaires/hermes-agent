"""Spoken progress lines in a call: the queue behind ``gateway/voice_progress.py``.

A turn's short mid-turn commentary ("Checking the logs.") or approval request reaches the adapter as one
synthesized file per line, or as audio still being synthesized (``gateway/voice_line_stream.py``), which
plays as it arrives. :class:`VoiceProgressLines` plays them one at a time in the order they were written,
never over other speech (an ack, an earlier line, the reply) and never while someone in the call is
talking; a line not yet started is dropped once the reply starts, the call changes, the turn ends or
it goes stale. A line plays as a closed :class:`MixerSpeech` under the call's mic guard like every
other bot utterance (``mic_guard``: paused in speaker mode; else someone talking over it cuts it).
Each ticket ends up saying why its line was not played (``drop_reason``) or how far it got
(``delivery``, ``cut_reason``), for the delivery ledger ``gateway/voice_progress.py`` reports it to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from plugins.platforms.discord.voice.streamed_reply import TALKED_OVER, MixerSpeech
from plugins.platforms.discord.voice.streaming_sink import LiveLine

logger = logging.getLogger(__name__)


@dataclass
class _GuildLines:
    epoch: int = 0  # bumped when a reply starts: tickets from before it never play
    tail: Optional[asyncio.Future] = None  # the last queued line's done future
    waiting: int = 0
    playing: Optional[MixerSpeech] = None
    yield_cut: Optional[MixerSpeech] = None  # the line a starting reply cut off


@dataclass
class ProgressTicket:
    """A queue place, taken synchronously so lines keep the order they were written in."""

    guild_id: int
    epoch: int
    state: _GuildLines
    prev: Optional[asyncio.Future]
    done: asyncio.Future
    written: float = field(default_factory=time.monotonic)
    waiting: bool = True
    started_at: Optional[float] = None
    drop_reason: Optional[str] = None  # why the line was not played
    delivery: Optional[tuple] = None  # ``MixerSpeech.delivery()`` once a started line ended
    cut_reason: Optional[str] = None  # why a started line stopped early
    talked_over: bool = False  # it stopped early because a person spoke


class VoiceProgressLines:
    """One adapter's progress-line queues, one per guild call."""

    # Lines may wait behind the one playing; past this they are dropped (stale before they'd play).
    MAX_WAITING = 2
    # How long a ready line waits for other speech to end and the person talking to finish.
    WAIT_SECONDS = 8.0
    # How long a starting reply lets a line that is mid-sentence finish before cutting it.
    YIELD_SECONDS = 4.0
    # A line not started this long after it was written describes work that has moved on.
    MAX_AGE_SECONDS = 12.0

    def __init__(self, adapter: Any, voice_mixer: Callable[[], Any]):
        self._adapter, self._voice_mixer = adapter, voice_mixer
        self._guilds: dict[int, _GuildLines] = {}

    def enabled(self, guild_id: int) -> bool:
        """Lines on and a mixer installed for this guild's call. A plain read, safe from the agent
        thread."""
        adapter = self._adapter
        return bool(adapter._voice_fx_cfg.get("progress_lines_enabled", True)) and \
            adapter._voice_mixers.get(guild_id) is not None

    def line_playing(self, guild_id: int) -> bool:
        state = self._guilds.get(guild_id)
        return state is not None and state.playing is not None and not state.playing.done

    @staticmethod
    def ticket_current(ticket: ProgressTicket) -> bool:
        """False once a reply started since the ticket was taken: its line will never play."""
        return ticket.state.epoch == ticket.epoch

    def reserve(self, guild_id: int) -> Optional[ProgressTicket]:
        """The next place in the call's queue, or None (lines off, no mixer, queue full). The holder
        must hand the ticket to :meth:`play` or :meth:`release`, or later lines wait for it."""
        if not self.enabled(guild_id):
            return None
        state = self._guilds.setdefault(guild_id, _GuildLines())
        if state.waiting >= self.MAX_WAITING:
            logger.info("[%s] Voice progress line dropped: %d already waiting (guild=%d)",
                        self._adapter.name, state.waiting, guild_id)
            return None
        state.waiting += 1
        ticket = ProgressTicket(guild_id=guild_id, epoch=state.epoch, state=state, prev=state.tail,
                                done=asyncio.get_running_loop().create_future())
        state.tail = ticket.done
        return ticket

    def release(self, ticket: ProgressTicket) -> None:
        """Give up a queue place (idempotent): the next line may play."""
        if ticket.waiting:
            ticket.waiting = False
            ticket.state.waiting -= 1
        if not ticket.done.done():
            ticket.done.set_result(None)
        if ticket.state.tail is ticket.done:
            ticket.state.tail = None

    def forget(self, guild_id: int) -> None:
        """The call ended: drop its queue state."""
        self._guilds.pop(guild_id, None)

    def _someone_talking(self, guild_id: int) -> bool:
        receiver = self._adapter._voice_receivers.get(guild_id)
        return bool(receiver is not None and receiver.someone_speaking())

    def _stale(self, ticket: ProgressTicket, mixer: Any, still_current: Optional[Callable[[], bool]],
               turn_working: Optional[Callable[[], bool]]) -> Optional[str]:
        if not self.ticket_current(ticket):
            return "the reply started"
        if mixer is None or getattr(mixer, "closed", False) or self._adapter._voice_mixers.get(ticket.guild_id) is not mixer:
            return "the voice call changed"
        if still_current is not None and not still_current():
            return "the turn ended or was interrupted"
        if turn_working is not None and not turn_working():
            return "the turn finished"
        if time.monotonic() - ticket.written > self.MAX_AGE_SECONDS:
            return "it went stale"
        return None

    async def play(self, ticket: ProgressTicket, audio: Any, *,
                   still_current: Optional[Callable[[], bool]] = None,
                   turn_working: Optional[Callable[[], bool]] = None) -> bool:
        """Speak one line (its file or its ``LineStream``; None when it has no audio) in its turn:
        after the lines queued before it, never over other speech, never started while someone is
        talking. Not started once a reply started since it was queued, the call changed,
        ``turn_working`` turned false (the answer is ready) or it went stale; cut when ``still_current`` turns false (the turn was interrupted). Always releases
        the ticket. True when the line played."""
        adapter, gid, state = self._adapter, ticket.guild_id, ticket.state
        mixer = adapter._voice_mixers.get(gid)
        speech: Optional[MixerSpeech] = None
        live: Optional[LiveLine] = None
        guard = contextlib.AsyncExitStack()

        def skip(reason: str) -> bool:
            logger.info("[%s] Voice progress line not played (guild=%d): %s", adapter.name, gid, reason)
            ticket.drop_reason = reason
            return False

        try:
            if ticket.prev is not None:
                await asyncio.shield(ticket.prev)
            if audio is None:
                return skip(self._stale(ticket, mixer, still_current, turn_working) or "speech synthesis failed")
            if reason := self._stale(ticket, mixer, still_current, turn_working):
                return skip(reason)
            voice_mixer = self._voice_mixer()
            live = None if isinstance(audio, str) else LiveLine(audio, float(adapter.STREAMED_TTS_STALL_SECONDS))
            pcm = await asyncio.to_thread(voice_mixer.decode_to_pcm, audio) if live is None else live.pcm()
            if not pcm:
                return skip("the synthesized audio did not decode")
            deadline = time.monotonic() + self.WAIT_SECONDS
            while True:
                if reason := self._stale(ticket, mixer, still_current, turn_working):
                    return skip(reason)
                if not mixer.speech_active and not self._someone_talking(gid):
                    break
                if time.monotonic() > deadline:
                    return skip("other speech or a person talking did not end in time")
                await asyncio.sleep(0.05)
            hold = await guard.enter_async_context(
                adapter.voice_mic_guard.bot_speaking(gid, lambda: speech is not None and speech.abort()))
            speech = MixerSpeech.open(voice_mixer, mixer, adapter._lead_silence_bytes() + pcm,
                                      gain=float(adapter._voice_fx_cfg.get("speech_gain", 1.0)),
                                      name="progress-line")
            if speech is None:
                return skip("the voice call closed")
            if live is None:
                speech.close()
            if ticket.waiting:
                ticket.waiting = False
                state.waiting -= 1
            state.playing = speech
            ticket.started_at = time.monotonic()
            logger.info("[%s] Playing voice progress line (guild=%d)", adapter.name, gid)
            ticket.cut_reason = await self._play_out(gid, speech, live, still_current)
            if hold.stopped:
                logger.info("[%s] Voice progress line cut: someone started talking (guild=%d)", adapter.name, gid)
                ticket.cut_reason, ticket.talked_over = TALKED_OVER, True
            speech.abort()  # a no-op once it played out
            ticket.delivery = speech.delivery() if live is None else live.delivery(speech)
            if ticket.cut_reason is None and ticket.delivery[0]:
                ticket.cut_reason = ("your reply started" if state.yield_cut is speech
                                     else "the voice call ended" if getattr(mixer, "closed", False)
                                     else "it was stopped")
            if self.ticket_current(ticket) and adapter._voice_mixers.get(gid) is mixer:
                adapter._reset_voice_timeout(gid)  # not while a reply that yielded to it owns the timer
            return True
        finally:
            if speech is not None and not speech.done:
                speech.abort()  # cancelled mid-line
                ticket.delivery = speech.delivery() if live is None else live.delivery(speech)
            if speech is not None and state.playing is speech:
                state.playing = None
            await guard.aclose()
            self.release(ticket)

    async def _play_out(self, gid: int, speech: MixerSpeech, live: Optional[LiveLine],
                        still_current: Optional[Callable[[], bool]]) -> Optional[str]:
        """Until the line ended, fed as it arrives when ``live``; why it stopped early, if it did."""
        adapter, limit = self._adapter, None
        while not speech.done:
            if still_current is not None and not still_current():
                logger.info("[%s] Voice progress line cut: the turn was interrupted (guild=%d)", adapter.name, gid)
                return "the turn was interrupted"
            if live is not None and not live.closed:
                await live.feed(speech)
                continue
            now = time.monotonic()
            limit = limit or now + speech.remaining_seconds() + float(adapter.PLAYBACK_TIMEOUT_PADDING)
            if now > limit:
                return "playback timed out"
            await asyncio.sleep(0.05)
        return live.cut_reason if live is not None else None

    async def yield_to_reply(self, guild_id: int) -> None:
        """A reply is about to play in the call: drop lines that have not started, and let one that
        is mid-sentence finish (bounded) so the two never layer."""
        state = self._guilds.get(guild_id)
        if state is None:
            return
        state.epoch += 1
        speech = state.playing
        if speech is None:
            return
        deadline = time.monotonic() + self.YIELD_SECONDS
        while not speech.done and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if not speech.done:
            state.yield_cut = speech  # the line's owner reports it as cut for the reply
            speech.abort()
