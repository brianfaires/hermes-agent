"""What a Hermes voice call can say, on the Discord adapter: event acknowledgements, streamed replies
and the ledger of what the call heard.

Fork-owned mixin of ``DiscordAdapter``; the pieces live in the sibling modules it calls. The adapter
module can be loaded under two names (``plugins.`` and ``hermes_plugins.``), so nothing here imports it
back: the mixer module and the logger come from the adapter itself (``_mixer_module``, ``_voice_log``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Optional

from agent.i18n import t
from gateway.platforms.base import AudioFormat, SendResult, StreamingTTSHandle
from hermes_cli.config import read_raw_config
from plugins.platforms.discord.voice import ack_files, delivery as voice_delivery
from plugins.platforms.discord.voice.ack_audio import AckAudio, AckPcm
from plugins.platforms.discord.voice.announcer import VoiceAnnouncer
from plugins.platforms.discord.voice.call_trace import DiscordCallTraceMixin
from plugins.platforms.discord.voice.heard_cue import DiscordHeardCueMixin
from plugins.platforms.discord.voice.mic_guard import MicGuard
from plugins.platforms.discord.voice.playback_meter import measure
from plugins.platforms.discord.voice.quiet_progress import QuietProgress
from plugins.platforms.discord.voice.streamed_reply import close_clip_source, play_clips
from plugins.platforms.discord.voice.streaming_sink import StreamedSpeech
from plugins.platforms.discord.voice_acknowledgements import ack_delay_seconds, call_phrases, select_phrase


def _config_section(name: str) -> dict[str, Any]:
    section = (read_raw_config() or {}).get(name)
    return section if isinstance(section, dict) else {}


# The mixer's native PCM: 48 kHz, stereo, 16-bit.
_PCM_BYTES_PER_SECOND = 48000 * 2 * 2


def _default_ack_phrases() -> list[str]:
    """The localized tool-call acks used when config and the catalog give none."""
    return [t(f"platform.discord.voice.ack_{i}") for i in range(1, 6)]


class DiscordCallSpeechMixin(DiscordCallTraceMixin, DiscordHeardCueMixin):
    if TYPE_CHECKING:  # the adapter's
        voice_progress_lines: Any
        _voice_mixers: dict[int, Any]
        _voice_text_channels: dict[int, int]
        _voice_fx_cfg: dict[str, Any]
        is_in_voice_channel: Callable[[int], bool]
        play_in_voice_channel: Callable[..., Any]
        send_voice: Callable[..., Any]
        name: str
        _auto_tts_disabled_chats: set[str]
        play_in_voice_channel: Callable[..., Any]
        send_voice: Callable[..., Any]
        name: str
        voice_mixer_active: Callable[[int], bool]
        _mixer_module: Callable[[], Any]
        _voice_log: logging.Logger
        _speak_on_mixer: Callable[..., Any]
        _playback_timeout_limit: Callable[[], int]
        PLAYBACK_TIMEOUT_PADDING: int
        _reset_voice_timeout: Callable[[int], None]

    # How long a started reply may sit silent on a stalled clip synthesis before it ends there.
    STREAMED_TTS_STALL_SECONDS = 12.0

    @property
    def voice_mic_guard(self) -> MicGuard:
        """The call mic policy (``voice/mic_guard.py``), created on first use."""
        guard = self.__dict__.get("_voice_mic_guard")
        return guard if guard is not None else self.__dict__.setdefault("_voice_mic_guard", MicGuard(self))

    @property
    def voice_ack_audio(self) -> AckAudio:
        """Acknowledgement audio kept per call (``voice/ack_audio.py``), created on first use."""
        acks = self.__dict__.get("_voice_ack_audio")
        return acks if acks is not None else self.__dict__.setdefault("_voice_ack_audio", AckAudio(self._synthesize_ack, self._ready_ack))

    @property
    def voice_announcer(self) -> VoiceAnnouncer:
        """Background results held for the call's pauses (``voice/announcer.py``), created on first use."""
        announcer = self.__dict__.get("_voice_announcer")
        return announcer if announcer is not None else self.__dict__.setdefault(
            "_voice_announcer", VoiceAnnouncer(self, self._mixer_module))

    @property
    def voice_streamed_speech(self) -> StreamedSpeech:
        """Replies spoken while the model writes them (``voice/streaming_sink.py``), created on first use."""
        sink = self.__dict__.get("_voice_streamed_speech")
        return sink if sink is not None else self.__dict__.setdefault("_voice_streamed_speech", StreamedSpeech(self))

    @property
    def voice_quiet_progress(self) -> QuietProgress:
        """Live calls that keep tool progress out of their chat (``voice/quiet_progress.py``)."""
        quiet = self.__dict__.get("_voice_quiet_progress")
        return quiet if quiet is not None else self.__dict__.setdefault(
            "_voice_quiet_progress", QuietProgress(lambda: self._voice_text_channels, self.is_in_voice_channel))

    def voice_quiets_tool_progress(self, chat_id: Any) -> bool:
        """True while ``chat_id``'s call is live and speaks for its progress: post no tool progress there."""
        return self.voice_quiet_progress.quiets(chat_id)

    # The gateway's streaming-TTS contract (``gateway/platforms/base.py``), spoken in the chat's call.
    def supports_streaming_tts(self, chat_id: str, audio_format: AudioFormat) -> bool:
        return self.voice_streamed_speech.supports(chat_id, audio_format)

    async def begin_streaming_tts(self, chat_id: str, audio_format: AudioFormat,
                                  metadata: Optional[dict[str, Any]] = None) -> Optional[StreamingTTSHandle]:
        return await self.voice_streamed_speech.begin(chat_id, audio_format)

    async def write_streaming_tts(self, handle: Any, chunk: bytes) -> None:
        await self.voice_streamed_speech.write(handle, chunk)

    async def end_streaming_tts_segment(self, handle: Any) -> None:
        self.voice_streamed_speech.end_segment(handle)

    async def finish_streaming_tts(self, handle: Any, *, interrupted: bool = False) -> None:
        self.voice_streamed_speech.finish(handle)

    async def abort_streaming_tts(self, handle: Any, error: Optional[str] = None) -> None:
        self.voice_streamed_speech.abort(handle)

    async def announce_in_voice(self, guild_id: int, audio_paths: list[str]) -> bool:
        """Speak a background result at the call's next pause (``voice/announcer.py``); False when
        this call plays such results at once."""
        return await self.voice_announcer.announce(guild_id, audio_paths, voice_delivery.current_reply_speaker())

    def voice_utterance_heard(self, guild_id: int) -> None:
        """The call took an allowed speaker's utterance: tick "heard you", and hold results until
        it is answered (``voice/announcer.py``)."""
        self.play_heard_cue(guild_id)
        self.voice_announcer.heard(guild_id)

    def voice_request_taken(self, guild_id: int) -> None:
        """The gateway has a transcript for the call's latest utterance: results wait for its answer."""
        self.voice_announcer.taken(guild_id)

    def voice_offers_results(self, guild_id: int) -> bool:
        """A background result arriving now is offered in one spoken line rather than read in full."""
        return self.voice_announcer.offers_results(guild_id)

    async def voice_task_check_in(self, guild_id: int, phrase: str, still_wanted: Callable[[], bool]) -> bool:
        """Say ``phrase`` about background work still running, at the call's next longer pause
        (``voice/announcer.py``). False when this call speaks no check-ins or the phrase could not
        be synthesized."""
        if not self.voice_announcer.checks_in(guild_id):
            return False  # switched off for this call: nothing synthesized
        async with self._owner_scope():
            pcm, why_not = await self.voice_ack_audio.pcm(guild_id, phrase)
        if pcm is None:
            self._voice_log.info("Voice task check-in skipped (guild=%d): %s", guild_id, why_not)
            return False
        return self.voice_announcer.check_in(guild_id, pcm, still_wanted)

    async def yield_voice_to_reply(self, guild_id: int) -> None:
        """A reply is about to play in the call: progress lines and announcements make way."""
        await self.voice_progress_lines.yield_to_reply(guild_id)
        await self.voice_announcer.yield_to_reply(guild_id)

    async def play_tts(self, chat_id: str, audio_path: str, **kwargs) -> SendResult:
        """Play auto-TTS audio in the chat's call, else send it as a file attachment. A reply for a
        chat whose call is ending (the bot leaving) or ended (voice now off for the chat) stays
        text only: it was synthesized for the call, never as a voice message."""
        for gid, text_ch_id in list(self._voice_text_channels.items()):
            if str(text_ch_id) != str(chat_id):
                continue
            if not self.is_in_voice_channel(gid):
                break
            await self.voice_streamed_speech.wait_turn(gid)
            self._voice_log.info("[%s] Playing TTS in voice channel (guild=%d)", self.name, gid)
            return SendResult(success=await self.play_in_voice_channel(gid, audio_path))
        else:
            if str(chat_id) not in self._auto_tts_disabled_chats:
                return await self.send_voice(chat_id=chat_id, audio_path=audio_path, **kwargs)
        self._voice_log.info("[%s] Voice reply kept as text only: this chat's voice call ended", self.name)
        return SendResult(success=False, error="the voice call ended")

    def _owner_scope(self) -> Any:
        """The owning profile's scope for work outside a turn (set by the runner), else none."""
        scope = getattr(self, "_voice_stt_scope", None)
        return scope() if callable(scope) else contextlib.nullcontext()

    async def _voice_call_joined(self, guild_id: int) -> None:
        """The bot just joined a call (receiver and mixer installed): read the call's switches from
        the owner profile's config, so an edit takes effect at the next join, and start loading the
        voice software and synthesizing the call's acknowledgements."""
        async with self._owner_scope():
            discord_cfg = await asyncio.to_thread(_config_section, "discord")
        if self.voice_mixer_active(guild_id):
            measure(self._voice_mixers[guild_id], guild_id)
        self.voice_mic_guard.join(guild_id, discord_cfg)
        self.voice_streamed_speech.join(guild_id, discord_cfg)
        self.voice_quiet_progress.join(guild_id, discord_cfg)
        self.voice_announcer.join(guild_id, discord_cfg.get("voice_announcements", True) is not False,
                                  offers=discord_cfg.get("voice_announcement_offers", True) is not False,
                                  check_ins=discord_cfg.get("voice_task_check_ins", True) is not False)
        if discord_cfg.get("voice_ack_cache", True) is not False and self.voice_mixer_active(guild_id):
            fx = getattr(self, "_voice_fx_cfg", None) or {}
            self.voice_ack_audio.join(guild_id, call_phrases(fx, _default_ack_phrases()), self._owner_scope)
        self._voice_sdk_load = asyncio.ensure_future(self._load_voice_sdk())  # kept: a bare task can be collected

    async def _load_voice_sdk(self) -> None:
        """Import the voice provider's SDK in a thread; only the first call after a start has to."""
        def load() -> None:
            from speech.synthesis.streaming import preload_streaming_provider  # may be the first import of it too
            preload_streaming_provider()
        async with self._owner_scope():
            await asyncio.to_thread(load)

    def _forget_voice_call(self, guild_id: int) -> None:
        """The call ended: drop its per-call state."""
        self.voice_progress_lines.forget(guild_id)
        voice_delivery.ledger_for(self).clear(guild_id)
        self.voice_mic_guard.forget(guild_id)
        self.voice_streamed_speech.forget(guild_id)
        self.voice_ack_audio.forget(guild_id)
        self.voice_announcer.forget(guild_id)
        self.voice_quiet_progress.forget(guild_id)

    def set_voice_speaker_mode(self, guild_id: int, on: bool) -> bool:
        """``/voice speakers on|off``: close the mic while the bot talks, for this call only. False
        when the bot is not in a call there."""
        return self.voice_mic_guard.set_speakers(guild_id, on)

    def note_voice_spoken(self, chat_id: Any, text: str) -> None:
        """``text`` is about to be spoken in the call bound to ``chat_id`` (``gateway/call_policy/echo.py``):
        in speaker mode the call drops it when the open speakers feed it back."""
        for gid, text_ch_id in list(self._voice_text_channels.items()):
            if str(text_ch_id) == str(chat_id):
                self.voice_mic_guard.note_spoken(gid, text)

    def _streaming_voice_guild(self, chat_id: str) -> Optional[int]:
        """Guild whose connected call is bound to ``chat_id`` and plays through a mixer, else None."""
        for gid, text_ch_id in self._voice_text_channels.items():
            if str(text_ch_id) == str(chat_id) and self.is_in_voice_channel(gid) and self._voice_mixers.get(gid) is not None:
                return gid
        return None

    def streams_tts_for_chat(self, chat_id: str) -> bool:
        """True when a reply for ``chat_id`` can start speaking on its first clip
        (:meth:`play_tts_clips`): the chat's call is connected and mixed."""
        return self._streaming_voice_guild(chat_id) is not None

    async def play_tts_clips(self, chat_id: str, clips: AsyncIterator[str], *,
                             complete: Optional[Callable[[], bool]] = None) -> SendResult:
        """Speak a reply whose audio arrives as ordered clip files: the first plays as soon as it
        decodes, each later one gaplessly behind it (``voice/streamed_reply.py``). Leaving the call,
        ``stop_speech`` or a stalled clip ends it early. ``success`` means a clip played;
        ``complete`` is the producer's word that every clip arrived (for the delivery ledger)."""
        gid = self._streaming_voice_guild(chat_id)
        mixer = self._voice_mixers.get(gid) if gid is not None else None
        if gid is None or mixer is None:
            await close_clip_source(clips)
            return SendResult(success=False, error="not in a mixed voice call")
        await self.voice_streamed_speech.wait_turn(gid)
        return SendResult(success=await play_clips(self, self._mixer_module(), gid, mixer, clips, complete))

    async def _text_to_speech(self, phrase: str, audio_path: str) -> dict[str, Any]:
        from tools.tts_tool import text_to_speech_tool
        return json.loads(await asyncio.to_thread(text_to_speech_tool, text=phrase, output_path=audio_path))

    def _record_clip_delivery(self, guild_id: int, kind: str, text: str, clip: Any, speaker) -> None:
        """How much of a played clip the call heard, for the person it answered (``voice/delivery.py``;
        an event ack or audio outside a turn's reply answers nobody)."""
        if clip is not None and speaker is not None:
            voice_delivery.record_spoken(self, guild_id, kind, text, *clip.delivery(),
                                         reason="stopped or interrupted", speaker=speaker)

    def record_voice_delivery(self, guild_id: int, kind: str, status: str, text: str = "", *,
                              speaker=None, **detail) -> None:
        """Note what the call heard of one spoken item (``voice/delivery.py``), for the call's bound
        text channel and the person it answered."""
        voice_delivery.record(self, guild_id, kind, status, text, speaker=speaker, **detail)

    def take_voice_delivery_notice(self, guild_id: Optional[int], chat_id, speaker=None) -> Optional[str]:
        """This chat's and speaker's pending delivery notice on the call, once (safe from the agent
        thread)."""
        return voice_delivery.ledger_for(self).take(guild_id, chat_id, speaker)

    def voice_reply_speaker(self, source: Any):
        """Context for playing a reply to ``source``: its delivery outcome is kept for that person."""
        return voice_delivery.reply_speaker(getattr(source, "user_id", None))

    async def play_ack_in_voice(self, guild_id: int, phrase: Optional[str] = None, *,
                                event: str = "tool_call", user_turn_count: int | None = None, model: str = "",
                                report_skips: bool = False, speaker=None,
                                still_wanted: Optional[Callable[[], bool]] = None) -> bool:
        """Speak a short ack over the ambient bed: the first tool call of a turn, or a catalog *event*
        (``voice_acknowledgements``); no-op without mixer/acks. ``report_skips`` logs every reason it
        did not play at WARNING (voice joins); otherwise DEBUG. ``speaker`` is the person whose turn
        it acknowledges: what the call heard of it goes to their delivery ledger (event acks have
        none and are not kept). With ``still_wanted`` (the tool-call ack) it first waits
        ``voice_fx.ack_delay_seconds`` and plays only if that still says yes: a quick answer needs
        no "On it"."""
        level = logging.WARNING if report_skips else logging.DEBUG

        def skip(reason: str, *args) -> bool:
            self._voice_log.log(level, "Voice %s ack not played (guild=%s): " + reason, event, guild_id, *args)
            return False

        if not self._voice_fx_cfg.get("ack_enabled"):
            return skip("discord.voice_fx.ack_enabled is off")
        mixer = self._voice_mixers.get(guild_id)
        if mixer is None:
            return skip("no voice mixer is installed")
        if still_wanted is not None:
            await asyncio.sleep(ack_delay_seconds(self._voice_fx_cfg))
            if not still_wanted():
                return skip("the tool finished or the turn answered within the delay")
        if phrase is None:
            phrase = select_phrase(self._voice_fx_cfg, event, user_turn_count, _default_ack_phrases(), model=model)
            if phrase is None:
                return skip("no phrase is configured or enabled for this event")
        # Event phrases never layer over live speech (e.g. the reply a /stop interrupts).
        if event != "tool_call" and mixer.speech_active:
            return skip("speech is already playing")
        # The tool-call ack never layers over a progress line, which already said what is happening.
        if event == "tool_call" and self.voice_progress_lines.line_playing(guild_id):
            return skip("a progress line is playing")
        if event == "tool_call" and self.voice_streamed_speech.speaking(guild_id):
            return skip("the reply is being spoken as it is written")
        binding = self._voice_text_channels.get(guild_id)
        try:
            pcm, why_not = await self.voice_ack_audio.pcm(guild_id, phrase)
            if pcm is None:
                return skip("%s", why_not)
            if self._voice_mixers.get(guild_id) is not mixer or self._voice_text_channels.get(guild_id) != binding:
                return skip("the voice call changed during synthesis")
            if event != "tool_call" and mixer.speech_active:
                return skip("speech started during synthesis")
            if event == "tool_call" and self.voice_progress_lines.line_playing(guild_id):
                return skip("a progress line started during synthesis")
            timeout = max(float(self._playback_timeout_limit()),
                          len(pcm) / _PCM_BYTES_PER_SECOND + float(self.PLAYBACK_TIMEOUT_PADDING))
            self.voice_mic_guard.note_spoken(guild_id, phrase)
            clip = await self._speak_on_mixer(guild_id, mixer, pcm, timeout)
            self._record_clip_delivery(guild_id, voice_delivery.ACK, phrase, clip, speaker)
            self._reset_voice_timeout(guild_id)
            return True
        except Exception:  # health: allow BLE001 -- moved as it was: any failure to speak an ack is logged and never ends the turn
            self._voice_log.log(level, "Voice %s ack failed (guild=%s)", event, guild_id, exc_info=True)
            return False

    async def _ready_ack(self, phrase: str) -> AckPcm:
        """One ack phrase as decoded PCM: from its kept file, else synthesized and kept for later calls."""
        kept = await asyncio.to_thread(lambda: ack_files.clip_path(_config_section("tts"), phrase))
        if await asyncio.to_thread(kept.is_file) and (
                pcm := await asyncio.to_thread(self._mixer_module().decode_to_pcm, str(kept))):
            return pcm, ""
        return await self._synthesize_ack(phrase, kept)

    async def _synthesize_ack(self, phrase: str, kept: Optional[Path] = None) -> AckPcm:
        """One ack phrase as decoded PCM (its file copied to ``kept``), or None and why not. Never
        raises: a failure is logged and the ack is skipped."""
        import uuid as _uuid
        audio_path = os.path.join(
            tempfile.gettempdir(), "hermes_voice", f"ack_{_uuid.uuid4().hex[:12]}.mp3",
        )
        os.makedirs(os.path.dirname(audio_path), exist_ok=True)
        try:
            result = await self._text_to_speech(phrase, audio_path)
            actual = result.get("file_path", audio_path)
            if not result.get("success") or not os.path.isfile(actual):  # health: allow ASYNC240 -- moved as it was: another await here would reorder the ack
                return None, f"text-to-speech failed: {result.get('error') or 'no audio file'}"
            pcm = await asyncio.to_thread(self._mixer_module().decode_to_pcm, actual)
            if pcm and kept is not None:
                with contextlib.suppress(OSError):  # not kept (a full disk): this ack still plays
                    await asyncio.to_thread(ack_files.keep, actual, kept)
            return (pcm, "") if pcm else (None, "the synthesized audio did not decode")
        except Exception:  # health: allow BLE001 -- a failed ack synthesis is logged and skips the ack; it never ends the turn
            self._voice_log.warning("Voice ack synthesis failed", exc_info=True)
            return None, "speech synthesis raised an error"
        finally:
            for p in {audio_path, locals().get("actual")}:
                if p and os.path.isfile(p):  # health: allow ASYNC240 -- moved as it was; also runs while the ack is cancelled
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

    async def acknowledge_voice_join(self, guild_id: int, *, source: dict, restarted: bool = False) -> bool:
        """Hand a successful plugin join, with the binding it admitted, to the gateway runner."""
        runner = getattr(self, "gateway_runner", None)
        if runner is None:
            self._voice_log.warning("Voice join ack not played (guild=%s): no gateway runner is attached", guild_id)
            return False
        return await runner._acknowledge_voice_join(self, guild_id, source, restarted=restarted)

    async def play_voice_event_ack(self, guild_id: int, event: str, *, user_turn_count: int | None = None,
                                   model: str = "", report_skips: bool = False) -> bool:
        """Speak a catalog event through the current mixer; the caller binds the owning profile scope."""
        return await self.play_ack_in_voice(guild_id, event=event, user_turn_count=user_turn_count, model=model,
                                            report_skips=report_skips)
