"""The call's microphone while the bot talks: closed (echo prevention) or open for barge-in.

Every place a Discord call speaks (the whole-file reply and acks, the streamed reply, progress lines,
announcements) holds :meth:`MicGuard.bot_speaking` for as long as its speech can play. What the
guard does depends on the call, as configured when the bot joined it:

- **Barge-in** (``discord.voice_barge_in``, the default, with the mixer installed): the mic stays
  open. A watcher samples whether audio is arriving from anyone allowed to talk to the bot (the
  check the receiver's turns pass; nobody else can duck or stop it) and feeds the barge-in rule
  (``gateway/call_policy/barge_in.py``): the bot's speech ducks, stops (every holder's ``stop`` runs
  and its :attr:`SpeechHold.stopped` is set, so the speaker reports the cut), or returns to full
  volume after a backchannel, whose audio (only the backchannelling speakers') is dropped so it
  never becomes a turn. Speech that stops
  the bot keeps buffering and ends as a normal turn, with at least the unclear end-of-utterance wait
  (``live_listen.note_cut_in``): people who cut in pause to think. With live transcription the
  watcher also asks whether the run's transcript holds a real word (``live_listen.heard_real_words``)
  and only a real word stops the bot (``voice_barge_in_needs_words``); speech that ducks it is
  marked (``live_listen.note_over_bot``) so a wordless or "mm-hmm" utterance is dropped.
- **Speaker mode** (``/voice speakers on`` for the current call), barge-in off, or no mixer: the
  receiver is paused while the bot talks, so the call's speakers never feed the bot's own voice back
  as a new turn. In speaker mode the tail of the bot's speech still plays after its hold ends
  (Discord's network and the listener's playback buffer), so the mic stays closed for
  ``discord.voice_speakers_tail_ms`` more, and an utterance whose transcript is mostly what the bot
  said lately (``gateway/call_policy/echo.py``: every speech path notes its text through
  :meth:`MicGuard.note_spoken`) is dropped (``discord.voice_speakers_drop_echo``, checked by
  ``live_listen.transcribe`` through :meth:`MicGuard.heard_itself`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional

from gateway.call_policy.barge_in import BargeInAction, BargeInDetector, BargeInThresholds
from gateway.call_policy.echo import SpokenEcho
from plugins.platforms.discord.voice.gc_hold import full_collections_held
from plugins.platforms.discord.voice.live_listen import heard_real_words, note_cut_in, note_over_bot

logger = logging.getLogger(__name__)

# How often the watcher samples the call while the bot talks (Discord sends a packet per 20 ms).
TICK_SECONDS = 0.02
# Audio this recent counts as "someone is talking now".
PRESENT_WINDOW_SECONDS = 0.1
# Speaker mode: how long the mic stays closed after the bot's speech ends (``voice_speakers_tail_ms``).
SPEAKERS_TAIL_MS = 800


@dataclass
class SpeechHold:
    """One speaker's hold on the mic. ``stopped`` once a barge-in stopped its speech."""

    stop: Callable[[], Any]
    stopped: bool = False


class _Muted:
    """A paused receiver, resumed once by :meth:`release`."""

    def __init__(self, receiver: Any):
        self._receiver = receiver
        if receiver is not None:
            receiver.pause()

    def release(self) -> None:
        receiver, self._receiver = self._receiver, None
        if receiver is not None:
            receiver.resume()


@dataclass
class _Episode:
    """One stretch of bot speech in a barge-in call, from the first hold to the last."""

    detector: BargeInDetector
    holds: list[SpeechHold] = field(default_factory=list)
    task: Optional[asyncio.Task] = None
    allowed: dict[int, bool] = field(default_factory=dict)  # user ID -> may talk to the bot
    run_sources: set[int] = field(default_factory=set)  # SSRCs heard in the current run of speech


@dataclass
class _Call:
    receiver: Any  # the call this state belongs to: a rejoin has a new receiver
    barge_in: bool
    thresholds: BargeInThresholds
    speakers: bool = False
    episode: Optional[_Episode] = None
    speakers_tail: float = SPEAKERS_TAIL_MS / 1000  # speaker mode: mic closed this long after speech
    drop_echo: bool = True  # speaker mode: drop an utterance that is the bot's own recent words


def _switch(discord_cfg: Any, key: str) -> bool:
    """A default-on ``discord`` switch; only an explicit false turns it off."""
    raw = discord_cfg.get(key, True) if isinstance(discord_cfg, dict) else True
    return str(raw).strip().lower() not in {"false", "0", "no", "off"}


def barge_in_enabled(discord_cfg: Any) -> bool:
    """``discord.voice_barge_in`` (default on); only an explicit false turns it off."""
    return _switch(discord_cfg, "voice_barge_in")


def speakers_tail_seconds(discord_cfg: Any) -> float:
    """``discord.voice_speakers_tail_ms`` in seconds; a missing, unreadable or negative value keeps
    the default."""
    raw = discord_cfg.get("voice_speakers_tail_ms", SPEAKERS_TAIL_MS) if isinstance(discord_cfg, dict) else None
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        ms = SPEAKERS_TAIL_MS
    return (ms if ms >= 0 else SPEAKERS_TAIL_MS) / 1000


class MicGuard:
    """One adapter's mic policy, per guild call."""

    def __init__(self, adapter: Any):
        self._adapter = adapter
        self._calls: dict[int, _Call] = {}
        self._spoken: dict[int, SpokenEcho] = {}  # guild -> what the bot said lately

    def join(self, guild_id: int, discord_cfg: Any) -> None:
        """The bot joined a call: fix its barge-in and speaker-mode settings from config for the
        call's lifetime."""
        receiver = self._adapter._voice_receivers.get(guild_id)
        self._calls[guild_id] = _Call(receiver, barge_in_enabled(discord_cfg),
                                      BargeInThresholds.from_config(discord_cfg),
                                      speakers_tail=speakers_tail_seconds(discord_cfg),
                                      drop_echo=_switch(discord_cfg, "voice_speakers_drop_echo"))
        logger.info("Voice barge-in %s for this call (guild=%d)",
                    "on" if self._calls[guild_id].barge_in else "off", guild_id)

    def forget(self, guild_id: int) -> None:
        self._spoken.pop(guild_id, None)
        call = self._calls.pop(guild_id, None)
        if call is not None and call.episode is not None and call.episode.task is not None:
            call.episode.task.cancel()

    def set_speakers(self, guild_id: int, on: bool) -> bool:
        """Speaker mode for the current call; False when the bot is in no call there."""
        call = self._current(guild_id)
        if call is None:
            return False
        call.speakers = bool(on)
        logger.info("Voice speaker mode %s (guild=%d)", "on" if on else "off", guild_id)
        return True

    def _current(self, guild_id: int) -> Optional[_Call]:
        call = self._calls.get(guild_id)
        receiver = self._adapter._voice_receivers.get(guild_id)
        return call if call is not None and receiver is not None and call.receiver is receiver else None

    def note_spoken(self, guild_id: int, text: str) -> None:
        """The bot is about to say ``text`` in this guild's call."""
        self._spoken.setdefault(guild_id, SpokenEcho()).note(time.monotonic(), text)

    def heard_itself(self, guild_id: int, transcript: str) -> bool:
        """True when the call is in speaker mode and ``transcript`` is mostly what the bot said
        lately: its own voice, heard back through open speakers."""
        call, spoken = self._current(guild_id), self._spoken.get(guild_id)
        return bool(call is not None and call.speakers and call.drop_echo and spoken is not None
                    and spoken.heard_back(time.monotonic(), transcript))

    def _spoke(self, guild_id: int) -> None:
        if (spoken := self._spoken.get(guild_id)) is not None:
            spoken.played(time.monotonic())

    def mute(self, guild_id: int) -> _Muted:
        """Close the mic now, whatever the call's mode (speech with no mixer to duck or stop)."""
        return _Muted(self._adapter._voice_receivers.get(guild_id))

    @contextlib.asynccontextmanager
    async def bot_speaking(self, guild_id: int, stop: Callable[[], Any]) -> AsyncIterator[SpeechHold]:
        """Hold the mic while the bot's speech can play; ``stop`` ends that speech on a barge-in. No
        full garbage collection starts by itself meanwhile (``gc_hold.py``)."""
        with full_collections_held():
            async with self._mic_held(guild_id, stop) as hold:
                yield hold

    @contextlib.asynccontextmanager
    async def _mic_held(self, guild_id: int, stop: Callable[[], Any]) -> AsyncIterator[SpeechHold]:
        hold = SpeechHold(stop)
        call = self._current(guild_id)
        listening = call is not None and call.barge_in and not call.speakers
        mixer = self._adapter._voice_mixers.get(guild_id) if listening else None
        if call is None or mixer is None:
            muted = self.mute(guild_id)
            try:
                yield hold
            finally:
                self._spoke(guild_id)
                tail = call.speakers_tail if call is not None and call.speakers else 0.0
                if tail > 0:  # the tail of the speech still plays from the listener's speakers
                    asyncio.get_running_loop().call_later(tail, muted.release)
                else:
                    muted.release()
            return
        episode = call.episode
        if episode is None:
            episode = call.episode = _Episode(BargeInDetector(call.thresholds))
            episode.task = asyncio.ensure_future(self._watch(guild_id, call, episode, mixer))
        episode.holds.append(hold)
        try:
            yield hold
        finally:
            self._spoke(guild_id)
            episode.holds.remove(hold)
            if not episode.holds and call.episode is episode:
                call.episode = None  # its watcher sees no holds and ends

    async def _watch(self, guild_id: int, call: _Call, episode: _Episode, mixer: Any) -> None:
        receiver, th = call.receiver, call.thresholds
        try:
            while episode.holds:
                talking = self._allowed_sources(guild_id, episode, receiver)
                sources = episode.run_sources | talking
                words = heard_real_words(self._adapter, guild_id, sources) if th.needs_words and sources else None
                action = episode.detector.feed(time.monotonic(), bool(talking), words)
                if words is not None and episode.detector.ducked:
                    note_over_bot(self._adapter, guild_id, sources)
                if action is BargeInAction.BACKCHANNEL:
                    receiver.discard_pending(episode.run_sources)  # "mm-hmm" never becomes a turn
                    episode.run_sources = set()
                episode.run_sources |= talking
                if action is BargeInAction.DUCK:
                    mixer.set_speech_level(th.duck_gain)
                elif action is BargeInAction.BACKCHANNEL:
                    mixer.set_speech_level(1.0)
                    logger.info("Voice barge-in: a short interjection was ignored (guild=%d)", guild_id)
                elif action is BargeInAction.STOP:
                    logger.info("Voice barge-in: someone talked over the bot; its speech stopped (guild=%d)",
                                guild_id)
                    if call.episode is episode:
                        call.episode = None  # speech after this starts a fresh episode
                    note_cut_in(self._adapter, guild_id, episode.run_sources)
                    for hold in list(episode.holds):
                        hold.stopped = True
                        hold.stop()
                    return
                await asyncio.sleep(TICK_SECONDS)
        finally:
            mixer.set_speech_level(1.0)

    def _allowed_sources(self, guild_id: int, episode: _Episode, receiver: Any) -> set[int]:
        """SSRCs whose audio is arriving now from someone allowed to talk to the bot. Each user is
        checked once per episode: the check reads config and the pairing store."""
        sources = set()
        for ssrc, user_id in receiver.recent_speakers(PRESENT_WINDOW_SECONDS).items():
            if user_id and user_id not in episode.allowed:
                client = self._adapter._client
                guild = client.get_guild(guild_id) if client is not None else None
                episode.allowed[user_id] = self._adapter._is_allowed_user(str(user_id), guild=guild, is_dm=False)
            if user_id and episode.allowed[user_id]:
                sources.add(ssrc)
        return sources
