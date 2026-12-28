"""Tool approvals and clarify questions in a live voice call: asked aloud, answered by speaking.

The agent thread blocks on the prompt while its card sits in the chat, where someone on a call cannot
see it. Here the prompt is also spoken (on the progress-line lane: mid-turn, never over other speech
or a person talking), one approval at a time, oldest first. While an approval waits, speech never
interrupts the turn, because that would withdraw the request: an answer resolves it, anything else
waits its turn and the request is asked again. What counts as an answer: ``call_policy.spoken_approvals``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from agent.i18n import t
from approval.gate import get_pending_gateway_approval, has_blocking_approval, list_gateway_approval_authority
from gateway.call_policy.spoken_approvals import approval_line, question_line, spoken_answer
from gateway.platforms.event import MessageEvent, MessageType
from gateway.voice_progress import progress_lines_for, speak_progress_line

logger = logging.getLogger(__name__)

# A prompt that could not be played (people talking, synthesis failed) is tried again, this often
# and this many times; the card in the chat stays answerable throughout.
_RETRY_SECONDS = 1.0
_MAX_ATTEMPTS = 5
_POLL_SECONDS = 0.25
# An unanswered request is asked again this often: a short "approve" said over the bot's own speech is
# dropped as an interjection, and someone hands-free has no other sign that it was not taken.
_REPEAT_SECONDS = 30.0


@dataclass
class _Ask:
    command: str = ""  # as it was put to the call (redacted): what an answer is judged against
    owed: bool = True  # to be spoken (again)
    heard: bool = False  # spoken to its end at least once
    unspeakable: bool = False  # the call has no voice for it: only the chat shows it


class SpokenApprovals:
    """A runner's approvals being asked aloud, by request id. Lives on the gateway loop."""

    def __init__(self) -> None:
        self._asks: dict[str, _Ask] = {}

    def heard(self, request_id: Any) -> bool:
        ask = self._asks.get(str(request_id))
        return ask is not None and ask.heard

    def being_asked(self, request_id: Any) -> bool:
        """True while the request is still to be read out: until then an "approve" is not for it."""
        ask = self._asks.get(str(request_id))
        return ask is not None and not ask.heard and not ask.unspeakable

    def shown_only(self, request_id: Any) -> bool:
        """True when the call cannot read requests out: the card in the chat is all there is."""
        ask = self._asks.get(str(request_id))
        return ask is not None and ask.unspeakable

    def command(self, request_id: Any) -> str:
        ask = self._asks.get(str(request_id))
        return ask.command if ask is not None else ""

    def expect(self, request_id: str, command: str = "") -> None:
        """The request is about to be asked (before :meth:`ask` gets to run on the loop)."""
        self._asks[request_id] = _Ask(command)

    def forget(self, request_id: str) -> None:
        self._asks.pop(request_id, None)

    def ask_again(self, request_id: Any) -> None:
        if (ask := self._asks.get(str(request_id))) is not None:
            ask.owed = True

    async def ask(self, session_key: str, request_id: str, speak: Callable[[Callable[[], bool]], Any]) -> None:
        """Speak one approval when it is the session's oldest, and again whenever it is owed, until it
        is settled. ``speak(still_wanted)`` returns True once the line played to its end, None when the
        call has no voice for it; talked over or failed, it is asked again and stays unheard."""
        ask = self._asks.setdefault(request_id, _Ask())

        def pending() -> bool:
            return any(a["request_id"] == request_id for a in list_gateway_approval_authority(session_key))

        def is_oldest() -> bool:
            return oldest_approval_id(session_key) == request_id

        try:
            asked_at = time.monotonic()
            while pending():
                if (ask.owed or time.monotonic() - asked_at > _REPEAT_SECONDS) and is_oldest():
                    ask.owed = False
                    played = await speak(pending)
                    ask.heard = bool(played) or ask.heard
                    ask.unspeakable = played is None and not ask.heard
                    asked_at = time.monotonic()
                await asyncio.sleep(_POLL_SECONDS)
        finally:
            self.forget(request_id)


def oldest_approval_id(session_key: str) -> Optional[str]:
    """The approval a spoken "approve" would answer, or None."""
    return (get_pending_gateway_approval(session_key) or {}).get("request_id")


def approval_for_command(runner: Any, session_key: str, command: str) -> Optional[str]:
    """The approval a spoken ``/approve`` or ``/deny`` (the call's phrase aliases) may resolve: the oldest,
    if the call was asked it or can only be shown it. Denying the only one is always allowed."""
    asks, request_id = spoken_approvals(runner), oldest_approval_id(session_key)
    if asks.heard(request_id) or asks.shown_only(request_id):
        return request_id
    only_one = len(list_gateway_approval_authority(session_key)) == 1
    return request_id if command.startswith("/deny") and only_one else None


def spoken_approvals(runner: Any) -> SpokenApprovals:
    """The runner's one :class:`SpokenApprovals`, created on first use."""
    return runner.__dict__.setdefault("_spoken_approvals", SpokenApprovals())


async def _speak(runner: Any, source: Any, line: str, still_wanted: Callable[[], bool]) -> Optional[bool]:
    """Say *line* in *source*'s call. None when nothing can say it there (no call, spoken lines off, or
    Grok Voice, which speaks its own notice); False when the prompt settled first or never played whole."""
    for _attempt in range(_MAX_ATTEMPTS):
        guild_id, adapter = runner._voice_ack_guild_for(source), runner._delivery_adapter_for(source)
        if not still_wanted():
            return False
        if progress_lines_for(adapter, guild_id) is None:
            return None
        session_for = getattr(adapter, "voice_realtime_session", None)
        if session_for is not None and session_for(guild_id) is not None:
            return None
        if await speak_progress_line(adapter, source, guild_id, line, still_wanted, whole=True):
            return True
        await asyncio.sleep(_RETRY_SECONDS)
    logger.warning("A prompt could not be spoken in the call yet; it is in the chat (chat=%s)", source.chat_id)
    return False


def _in_call(turn: Any) -> Any:
    """The turn's runner when its chat has a live call to speak in, else None."""
    runner, source = getattr(turn, "_runner", None), getattr(turn._ctx, "source", None)
    voice_guild_for = getattr(runner, "_voice_ack_guild_for", None)
    return runner if voice_guild_for is not None and voice_guild_for(source) is not None else None


def ask_approval_aloud(turn: Any, request_id: Optional[str], command: str, reason: str) -> None:
    """Agent thread: the turn's chat is being asked to approve *command* (already redacted)."""
    runner, ctx = _in_call(turn), turn._ctx
    if runner is None or not request_id:
        return
    line, asks = approval_line(command, reason), spoken_approvals(runner)
    asks.expect(request_id, command)
    if turn._schedule(asks.ask(ctx.session_key or "", request_id,
                               lambda wanted: _speak(runner, ctx.source, line, wanted)),
                      "Spoken approval failed to schedule") is None:
        asks.forget(request_id)


def ask_question_aloud(turn: Any, clarify_id: str, question: str, choices: Optional[list[str]]) -> None:
    """Agent thread: the turn's chat is being asked a clarify question."""
    from approval.clarify_gateway import get_pending
    runner = _in_call(turn)
    if runner is not None:
        question = question.removesuffix(f"\n{t('gateway.clarify.skip_hint')}")
        turn._schedule(_speak(runner, turn._ctx.source, question_line(question, choices),
                              lambda: get_pending(clarify_id) is not None),
                       "Spoken question failed to schedule")


def said_in_call(event: MessageEvent) -> bool:
    """True for a call utterance; a voice note (an attached recording) is not one."""
    return event.message_type == MessageType.VOICE and not event.media_urls


def speech_holds_for_approval(event: MessageEvent, session_key: str) -> bool:
    """True for something said in a call while the session's turn waits on an approval: interrupting
    the turn would withdraw the request. A spoken command (``/stop``) still acts at once."""
    return said_in_call(event) and not event.get_command() and has_blocking_approval(session_key)


def spoken_approval_answer(runner: Any, event: MessageEvent, session_key: str) -> Optional[tuple[str, str]]:
    """``(verb, args)`` when *event*'s speech answers the session's oldest approval, else None; the
    request is then asked again."""
    pending = get_pending_gateway_approval(session_key)
    if pending is None or not speech_holds_for_approval(event, session_key):
        return None
    asks, request_id = spoken_approvals(runner), pending.get("request_id")
    answer = spoken_answer(event.text or "", asks.command(request_id) or str(pending.get("command") or ""),
                           heard=asks.heard(request_id), shown=asks.shown_only(request_id))
    event.spoken_approval_id = request_id if answer else None
    if answer is None:
        logger.info("Speech during a pending approval was not an answer; asking again (session=%s)", session_key)
        asks.ask_again(request_id)
    return answer


def prompt_waits_for_speech(session_key: str) -> bool:
    """True while an approval or a clarify question is open: the next utterance answers it, so it is
    never joined to the request that raised it."""
    from approval.clarify_gateway import has_pending
    return has_blocking_approval(session_key) or has_pending(session_key)
