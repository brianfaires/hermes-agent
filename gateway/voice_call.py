"""Fork-owned half of a gateway voice call: spoken event acknowledgements, plugin-join adoption, the
STT profile scope, the call's listening policy, the transcript echo, ``/voice repeat`` and
``/voice speakers``. ``gateway/run_voice.py`` composes :class:`GatewayVoiceCallMixin`; ``gateway.run``
internals are imported inside bodies (import cycle)."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable

from agent.i18n import t
from agent.memory_provider import is_trivial_prompt
from agent.turn_failure_copy import FAILED_TURN_NOTICE
from gateway.call_policy import SpokenReply, TaskCheckIns, check_in_line, start_call_trace
from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy
from gateway.call_policy.split_requests import SplitRequests
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, parse_session_key
from gateway.session_transcript import TranscriptReadError
from gateway.slash_commands_status import history_unreadable
from gateway.voice_approval import prompt_waits_for_speech

logger = logging.getLogger("gateway.run")  # log-record parity with the origin module

_RESULT_ORIGINS = frozenset({"delegation_result", "process_notification"})
_OFFER_NOTE = (
    "[Voice call: the person is mid-conversation in the call, so do not read this result aloud. "
    "Open your reply with ONE short spoken line that offers it, naming what is ready and what you "
    "were just talking about, e.g. \"Separately, your LED rundown is ready. Want it now, or stay on "
    "the game?\" Only that first line is spoken. Then, after a blank line, give the result in full "
    "for the chat. If they say yes, tell them the result.]")

# Startup publishes an adapter only after every primary platform's connect settles
# (``_start_aggregate_connect_results``), so a join ack fired from inside connect() waits this long for it.
_JOIN_ACK_PUBLISH_WAIT_SECONDS = 180.0

_event_ack_tasks: set[asyncio.Task] = set()
_recall_ahead_tasks: set[asyncio.Task] = set()
_CHECK_IN_POLL_SECONDS = 5.0
_captured_event_acks: ContextVar[list | None] = ContextVar("captured_voice_event_acks", default=None)
_transcript_echo_tasks: set[asyncio.Task] = set()


async def _send_transcript_echo(channel, text: str) -> None:
    """Post a voice transcript echo; best effort, as the inline send was."""
    try:
        await channel.send(text)
    except Exception:  # the turn already started; a lost echo only costs the channel its transcript line
        logger.debug("voice transcript echo failed", exc_info=True)


def _running_tasks_for_chat(chat_id: str, profile: object) -> dict[str, float]:
    """Background delegations still running for the call's text channel, by id -> start time."""
    from agent.subagents.background import list_async_delegations
    running = {}
    for record in list_async_delegations():
        origin = parse_session_key(str(record.get("session_key") or "")) or {}
        if (record.get("status") == "running" and origin.get("platform") == Platform.DISCORD.value
                and origin.get("chat_id") == chat_id and origin.get("profile") == profile):
            running[str(record["delegation_id"])] = float(record.get("dispatched_at") or 0.0)
    return running


async def _task_check_in_loop(adapter, guild_id: int, chat_id: str, profile: object) -> None:
    """While the call stays bound to ``chat_id``: each background task started from that chat gets
    one spoken check-in once it has run a minute (``call_policy.task_check_ins``)."""
    check_ins = TaskCheckIns()

    def any_running(ids: frozenset) -> Callable[[], bool]:
        return lambda: bool(ids & _running_tasks_for_chat(chat_id, profile).keys())

    while adapter.is_in_voice_channel(guild_id) and str(adapter._voice_text_channels.get(guild_id)) == chat_id:
        if due := frozenset(check_ins.due(_running_tasks_for_chat(chat_id, profile), time.time())):
            await adapter.voice_task_check_in(guild_id, check_in_line(len(due)), any_running(due))
        await asyncio.sleep(_CHECK_IN_POLL_SECONDS)


def _track_echo(task: asyncio.Task) -> None:
    """Hold a strong reference until the background echo finishes (the loop keeps only weak ones)."""
    _transcript_echo_tasks.add(task)
    task.add_done_callback(_transcript_echo_tasks.discard)


def play_voice_event_ack(runner, source: SessionSource, event: str, *,
                         user_turn_count: int | None = None, model: str = "") -> asyncio.Task:
    """Speak a voice event acknowledgement (``cancellation``, ``model_switch``, ``session_resume``,
    ``join``, ...) on *source*'s bound Discord call, in the background so a command reply never
    waits on TTS. The one hook every event site calls; the adapter owns the phrase catalog."""
    task = asyncio.get_running_loop().create_task(
        _speak_voice_event_ack(runner, source, event, user_turn_count=user_turn_count, model=model))
    _event_ack_tasks.add(task)
    task.add_done_callback(_event_ack_tasks.discard)
    if (captured := _captured_event_acks.get()) is not None:
        captured.append(task)
    return task


@contextmanager
def capture_voice_event_acks():
    """Collect the event-ack tasks scheduled inside the block (same task), so a command can hand
    them to its reply (:class:`gateway.voice_reply.VoiceAckReply`)."""
    tasks: list[asyncio.Task] = []
    token = _captured_event_acks.set(tasks)
    try:
        yield tasks
    finally:
        _captured_event_acks.reset(token)


def _ack_skipped(report: bool, event: str, reason: str, *args) -> bool:
    """Log why an event acknowledgement did not play: WARNING when the caller asked for one (a voice
    join must never be silently mute), DEBUG for routine events such as a model switch with no call."""
    logger.log(logging.WARNING if report else logging.DEBUG,
               "Voice %s acknowledgement skipped: " + reason, event, *args)
    return False


async def _speak_voice_event_ack(runner, source: SessionSource, event: str, *,
                                 user_turn_count: int | None = None, model: str = "",
                                 report_skips: bool = False) -> bool:
    """Best-effort speech only on the source's existing, enabled voice binding, by the bot that
    answers it (a multiplexed secondary's call lives on its own adapter), in its profile scope."""
    if source.platform != Platform.DISCORD or source.profile_route_rejected:
        return _ack_skipped(report_skips, event, "source is not an admitted Discord route (chat=%s)",
                            source.chat_id)
    try:
        guild_id = runner._voice_ack_guild_for(source)
        if type(guild_id) is not int:
            return _ack_skipped(report_skips, event, "no active voice call is bound to chat %s",
                                source.chat_id)
        adapter = runner._delivery_adapter_for(source)
        speak = getattr(adapter, "play_voice_event_ack", None)
        if not callable(speak):
            return _ack_skipped(report_skips, event, "the delivery adapter cannot speak event acks")
        if str(source.chat_id) in getattr(adapter, "_auto_tts_disabled_chats", set()):
            return _ack_skipped(report_skips, event, "voice mode is off for chat %s", source.chat_id)
        # Grok Voice owns a live session's speaker, as it does for the tool-call ack (run_turn_progress).
        session_for = getattr(adapter, "voice_realtime_session", None)
        if callable(session_for) and session_for(guild_id) is not None:
            return _ack_skipped(report_skips, event, "Grok Voice speaks for the call in guild %s", guild_id)
        async with runner._async_profile_scope_for_source(source):
            if adapter._voice_text_channels.get(guild_id) != int(source.chat_id):
                return _ack_skipped(report_skips, event, "the voice binding of guild %s moved off chat %s",
                                    guild_id, source.chat_id)
            # Only a reporting caller passes the flag, so older adapters keep their signature.
            extra = {"report_skips": True} if report_skips else {}
            played = await speak(guild_id, event, user_turn_count=user_turn_count, model=model, **extra)
            if played is not True:
                return _ack_skipped(report_skips, event, "the adapter did not play it (guild=%s)", guild_id)
            return True
    except Exception:
        logger.log(logging.WARNING if report_skips else logging.DEBUG,
                   "Voice %s acknowledgement failed", event, exc_info=True)
        return False


def _message_text(content) -> str:
    """Plain text of a transcript message's content; multimodal parts are flattened."""
    if isinstance(content, list):
        parts = (p.get("text") for p in content if isinstance(p, dict) and p.get("type") in {"text", "output_text"})
        return "\n".join(p for p in parts if isinstance(p, str) and p).strip()
    return content.strip() if isinstance(content, str) else ""


class GatewayVoiceCallMixin:
    def _in_live_call(self, source: SessionSource) -> bool:
        """Whether this chat is holding a spoken conversation right now: the bot is connected to the
        voice call bound to exactly this chat, and the chat's mode reads replies aloud in full.
        ``/voice off`` and ``/voice memo`` in a call answer in text, and Grok Voice speaks for itself."""
        modes = getattr(self, "_voice_mode", None) or {}
        if source.platform != Platform.DISCORD or modes.get(self._voice_key_for_source(source)) not in {"voice_only", "all"}:
            return False
        adapter = self._delivery_adapter_for(source)
        bindings = getattr(adapter, "_voice_text_channels", None)
        if not isinstance(bindings, dict) or self._voice_supervisor_owns_chat(source):
            return False
        return any(str(chat) == str(source.chat_id) and adapter.is_in_voice_channel(guild) is True
                   for guild, chat in list(bindings.items()))

    async def _acknowledge_voice_join(self, adapter, guild_id: int, source: dict, *, restarted: bool) -> bool:
        """Adopt a successful native plugin join (with the binding it actually admitted) as a voice
        session, exactly as ``/voice join`` would, then speak its acknowledgement.

        The plugin join only connects and binds; without the session state the bound chat keeps any
        persisted ``/voice off`` (every ``/voice leave`` and inactivity timeout writes one), which
        silently muted spoken replies to the call. Every skip logs a WARNING."""
        origin = SessionSource.from_dict(source)
        event = "restart_join" if restarted else "join"
        if not await self._await_delivery_adapter(adapter, origin):
            return _ack_skipped(True, event, "the joining adapter does not deliver for chat %s (guild=%s)",
                                origin.chat_id, guild_id)
        if self._voice_ack_guild_for(origin) != guild_id:
            return _ack_skipped(True, event, "chat %s is not bound to an active voice call in guild %s",
                                origin.chat_id, guild_id)
        self._wire_voice_session(adapter, origin)
        start_call_trace(self, adapter, guild_id, origin)
        self._start_voice_task_check_ins(adapter, guild_id, origin)
        self._apply_voice_mode(adapter, self._voice_key_for_source(origin), origin.chat_id, "all")
        return await self._speak_voice_join_ack(origin, guild_id, event)

    async def _await_delivery_adapter(self, adapter, origin: SessionSource) -> bool:
        """True once *adapter* is the bot that delivers for *origin*.

        A startup autojoin fires from the adapter's ready event inside ``connect()``, before the
        runner publishes the adapter (``_publish_primary_adapter``), so nothing delivers for the chat
        yet and the restart greeting was skipped. Wait (bounded) for publication; a different bot
        delivering fails at once."""
        deadline = time.monotonic() + _JOIN_ACK_PUBLISH_WAIT_SECONDS
        while (current := self._delivery_adapter_for(origin)) is not adapter:
            if current is not None or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)
        return True

    async def _speak_voice_join_ack(self, origin: SessionSource, guild_id: int, event: str) -> bool:
        """Speak the join phrase (*event*, or ``busy`` mid-turn) on the adopted call; every skip warns."""
        return await _speak_voice_event_ack(self, origin, self._voice_join_event(origin, event), report_skips=True)

    def _voice_join_event(self, source: SessionSource, event: str) -> str:
        """Joining while the bound session is mid-turn speaks ``busy`` instead of *event*."""
        running, key_for = getattr(self, "_is_session_running", None), getattr(self, "_session_key_for_source", None)
        return "busy" if running and key_for and running(key_for(source)) else event

    def _wire_voice_session(self, adapter, source: SessionSource) -> None:
        """Runner callbacks a voice call needs, shared by ``/voice join`` and plugin joins: transcript
        routing (``/voice leave`` clears it), disconnect cleanup back to ``off``, and the live mode the
        inactivity timer reads so it doesn't disconnect a deliberately text-only (/voice off) session."""
        self._bind_voice_input_callback(adapter)
        voice_profile = self._adapter_profile_for_source(source)
        if hasattr(adapter, "_on_voice_disconnect"):
            adapter._on_voice_disconnect = functools.partial(
                self._handle_voice_timeout_cleanup, adapter=adapter)
        if hasattr(adapter, "_voice_mode_getter"):
            adapter._voice_mode_getter = lambda chat_id: self._voice_mode.get(
                self._voice_key(Platform.DISCORD, str(chat_id), profile=voice_profile), "off")

    def _voice_capture_scope(self, adapter):
        """``async with`` scope for STT on *adapter*'s voice receive path: its OWNER profile's.

        The listen loop runs outside any turn, and a plugin listener or timer task can spawn it from a
        context with no profile scope, so under multiplexing an unscoped ``get_secret`` in the STT
        provider fails closed and every utterance is dropped. The bot that captured the audio is the
        one whose STT config and credentials apply, as its voice config already is
        (``_owner_voice_config``). A secondary whose profile no longer resolves binds nothing: its
        reads keep failing closed rather than borrowing the launch profile's."""
        from gateway.run import _async_profile_runtime_scope
        # Static helpers called on their class: this mixin is also used without the adapter mixin.
        from gateway.run_adapters import GatewayAdapterLifecycleMixin as lifecycle
        owner = getattr(adapter, "_owner_profile", None)
        home = lifecycle._routed_profile_home(owner) if isinstance(owner, str) and owner else None
        return lifecycle._async_scope_or_null(_async_profile_runtime_scope, home)

    def _voice_speakers_command(self, event: MessageEvent, choice: list[str]) -> str:
        """``/voice speakers on|off``: speaker mode for the call bound to this chat, until it ends.
        On, the mic closes while the bot talks (open speakers would feed it its own voice); off,
        talking over the bot interrupts it again (barge-in)."""
        if choice not in (["on"], ["off"]):
            return t("gateway.voice.speakers_usage")
        guild_id = self._voice_ack_guild_for(event.source)
        set_mode = getattr(self._delivery_adapter_for(event.source), "set_voice_speaker_mode", None)
        if guild_id is None or not callable(set_mode) or not set_mode(guild_id, choice == ["on"]):
            return t("gateway.voice.channel_not_joined")
        return t("gateway.voice.speakers_on" if choice == ["on"] else "gateway.voice.speakers_off")
    async def _voice_listen_policy(self, adapter) -> ListenPolicy:
        """How a call on *adapter* listens, read when the call starts in its owner profile's scope
        (the one its STT runs under): the waits (``discord.voice_endpoint``) and, when
        ``voice.streaming_stt`` allows it and the STT provider has a live wire, a live transcription
        session per utterance."""
        from hermes_cli.config import load_config_readonly
        from speech.transcription.streaming import streaming_available
        async with self._voice_capture_scope(adapter):
            config = await asyncio.to_thread(load_config_readonly)
            try:
                live = await asyncio.to_thread(streaming_available, None, "conversation")
            except Exception:  # health: allow BLE001 -- a broken STT setup costs live transcription, never the call
                logger.warning("Voice call live transcription unavailable; utterances are uploaded", exc_info=True)
                live = False
        discord = config.get("discord")
        return ListenPolicy(
            EndpointWaits.from_config(discord.get("voice_endpoint") if isinstance(discord, dict) else None),
            functools.partial(self._open_voice_stt_stream, adapter) if live else None)

    async def _open_voice_stt_stream(self, adapter):
        """One utterance's live STT session on *adapter*'s call, opened in its owner profile's scope
        (provider and credentials; the session's worker keeps it), or None. The call decides where
        speech ends, so the provider commits only when the call finalizes it."""
        from speech.transcription.streaming import open_streaming_session
        async with self._voice_capture_scope(adapter):
            return await asyncio.to_thread(
                functools.partial(open_streaming_session, purpose="conversation", caller_endpointed=True))

    async def _voice_speaker_paused(self, guild_id: int, user_id: int, transcript: str, *, adapter) -> None:
        """A speaker stopped talking and the call is still waiting to see whether they go on: start the
        memory lookup on their words so far."""
        try:
            source = self._voice_channel_source(adapter, guild_id, user_id)  # ty: ignore[missing-attribute]
            if source is not None and not source.profile_route_rejected:
                await self._recall_ahead(source, transcript)
        except Exception:  # health: allow BLE001 -- the turn does its own lookup; a head start never costs the call
            logger.debug("Voice call memory head start failed (guild=%s)", guild_id, exc_info=True)

    def _recall_ahead_soon(self, source: SessionSource, text: str) -> None:
        """:meth:`_recall_ahead` in the background: the turn being admitted never waits on it."""
        async def start() -> None:
            try:
                await self._recall_ahead(source, text)
            except Exception:  # health: allow BLE001 -- as above
                logger.debug("Voice call memory head start failed", exc_info=True)
        task = asyncio.get_running_loop().create_task(start())
        _recall_ahead_tasks.add(task)
        task.add_done_callback(_recall_ahead_tasks.discard)

    async def _recall_ahead(self, source: SessionSource, text: str) -> None:
        """Hand *text* to the memory of the session's agent, in its profile's scope, so the turn finds
        the lookup under way. A session with no agent yet (its first question) has no head start, and
        words that answer a waiting approval or question need none."""
        session_key = self._session_key_for_source(source)  # ty: ignore[missing-attribute]
        if is_trivial_prompt(text) or prompt_waits_for_speech(session_key):
            return
        agent = self._resident_agent_for(session_key)  # ty: ignore[missing-attribute]
        memory = getattr(agent, "_memory_manager", None)
        if memory is None:
            return
        async with self._async_profile_scope_for_source(source):  # ty: ignore[missing-attribute]
            await asyncio.to_thread(memory.recall_ahead, text, session_id=agent.session_id)

    def _split_voice_requests(self) -> SplitRequests:
        """The runner's open spoken requests, created on first use (every hop is on the gateway loop)."""
        return self.__dict__.setdefault("_voice_split_requests", SplitRequests())

    def _join_split_voice_request(self, source: SessionSource, transcript: str) -> str:
        """The text a call utterance runs on: joined to the speaker's previous one while that one's
        turn is still running and its reply has not started playing, so a request said in two
        breaths restarts as one turn instead of the second half answering alone. Only under
        ``busy_input_mode: interrupt``, where the new utterance interrupts the running turn; queue
        and steer keep the fragment as it is. An utterance said while a prompt waits answers that
        prompt, so it stands alone."""
        session_key = self._session_key_for_source(source)
        if prompt_waits_for_speech(session_key):
            return transcript
        unanswered = (self._effective_busy_input_mode(source) == "interrupt"
                      and self._is_session_running(session_key))
        text = self._split_voice_requests().text_for((session_key, source.user_id), transcript,
                                                     unanswered=unanswered)
        if text != transcript:
            logger.info("Voice request continued before its reply (%d + %d chars): one turn on both",
                        len(text) - len(transcript) - 1, len(transcript))
            self._note_superseded_voice_turn(session_key, source)
        return text

    def _note_superseded_voice_turn(self, session_key: str, source: SessionSource) -> None:
        """The speaker's running turn is about to be interrupted and re-run on the joined request:
        remember its run generation, so the notice it ends with is dropped (``_voice_turn_superseded``)."""
        state = self._peek_session_state(session_key)
        running = state.turn.running_event() if state is not None else None
        if running is not None and str(getattr(running.source, "user_id", "")) == str(source.user_id):
            superseded = self.__dict__.setdefault("_voice_superseded_turns", {})
            superseded[session_key] = self._current_session_run_generation(session_key)

    def _voice_turn_superseded(self, event: MessageEvent, run_generation, agent_result: dict) -> bool:
        """True for a spoken turn its speaker's next utterance cancelled before it replied, having run
        no tool: that utterance re-runs this request joined to it, so the turn's "not processed, send
        it again" notice is neither spoken nor posted. A typed turn keeps its notice."""
        if event.message_type != MessageType.VOICE or not (agent_result.get("interrupted") or agent_result.get("failed")):
            return False
        superseded = self.__dict__.get("_voice_superseded_turns") or {}
        session_key = self._session_key_for_source(event.source)
        if run_generation is None or superseded.get(session_key) != run_generation:
            return False
        del superseded[session_key]
        return self._hmwa_failed_turn_notice(agent_result) == FAILED_TURN_NOTICE

    def _stopped_work_reply_in_call(self, event: MessageEvent) -> bool:
        """True for the turn on background work that was stopped on request (``completion_stopped``)
        while its chat's call is live: the stop's own reply already told the call and the chat, so
        this one plays nothing (no chime) and posts only if it carries an attachment. Its text stays
        in the session for the model."""
        return bool(event.internal and (event.metadata or {}).get("completion_stopped")
                    and self._voice_ack_guild_for(event.source) is not None)

    def _voice_offer_note(self, event: MessageEvent) -> list[str]:
        """A background result arriving while the person is mid-conversation in the call
        (``discord.voice_announcement_offers``): the model opens its reply with a one-line offer,
        and only that line is spoken (``_send_voice_reply``); the full reply still posts. Decided
        once, as the turn starts; the event remembers it."""
        if not event.internal or event.turn_origin() not in _RESULT_ORIGINS \
                or (event.metadata or {}).get("completion_stopped"):
            return []
        guild_id = self._voice_ack_guild_for(event.source)
        offers = getattr(self._delivery_adapter_for(event.source), "voice_offers_results", None)
        if guild_id is None or not callable(offers) or offers(guild_id) is not True:
            return []
        event._voice_offer = True
        return [_OFFER_NOTE]

    @staticmethod
    def _voice_call_quiets_progress(adapter, source: SessionSource) -> bool:
        """True when *source*'s chat is a live call's chat that posts no tool progress
        (``discord.voice_quiet_progress``, read by the adapter at join): the call speaks for it."""
        quiets = getattr(adapter, "voice_quiets_tool_progress", None)
        return callable(quiets) and quiets(source.chat_id) is True

    def _start_voice_task_check_ins(self, adapter, guild_id: int, source: SessionSource) -> None:
        """The call in ``guild_id`` just joined for ``source``'s chat: watch its background tasks
        for their one check-in each (``discord.voice_task_check_ins``, read by the adapter at join).
        A rejoin replaces the previous watch."""
        if not callable(getattr(adapter, "voice_task_check_in", None)):
            return
        profile = (parse_session_key(self._session_key_for_source(source)) or {}).get("profile")
        watches = self.__dict__.setdefault("_voice_task_check_in_watches", {})
        if (previous := watches.pop((id(adapter), guild_id), None)) is not None:
            previous.cancel()
        watches[(id(adapter), guild_id)] = asyncio.get_running_loop().create_task(
            _task_check_in_loop(adapter, guild_id, str(source.chat_id), profile))

    def _voice_reply_started(self, source: SessionSource) -> None:
        """A reply to *source*'s speaker started playing in the call: their request is answered."""
        self._split_voice_requests().answered((self._session_key_for_source(source), source.user_id))

    async def _voice_repeat_last_reply(self, event: MessageEvent) -> str:
        """``/voice repeat``: the session's last assistant reply, returned as this command's reply and
        spoken in full, so a spoken request hears it again through the normal auto-TTS path with no
        model call."""
        session_entry = await self.async_session_store.get_or_create_session(event.source)
        try:
            history = await self.async_session_store.load_transcript(session_entry.session_id)
        except TranscriptReadError:
            return history_unreadable()
        for message in reversed(history):
            # display_kind rows are display-only notices, not something the agent said.
            if message.get("role") == "assistant" and not message.get("display_kind"):
                if text := _message_text(message.get("content")):
                    return SpokenReply(text, text)
        return t("gateway.voice.repeat_none")
