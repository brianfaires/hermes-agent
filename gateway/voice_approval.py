"""Tool approvals and clarify questions in a live voice call: asked aloud, answered by speaking.

The agent thread blocks on the prompt while its card sits in the chat, where someone on a call cannot
see it. Here the prompt is also spoken (on the progress-line lane: mid-turn, never over other speech
or a person talking), one approval at a time, oldest first. While an approval waits, speech never
interrupts the turn, because that would withdraw the request: an answer resolves it, a question is
answered on the side (the ``/btw`` engine: no tools, the turn untouched), anything else waits its turn;
then the request is asked again. What counts as an answer or a question: ``call_policy.spoken_approvals``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from agent.i18n import t
from agent.redact import redact_approval_display
from agent.side_question import answer_side_question, render_history_for_side_question, trim_snapshot_for_fork
from approval.gate import (
    gateway_approval_changes, get_pending_gateway_approval, has_blocking_approval, list_gateway_approval_authority)
from gateway.call_policy.spoken_approvals import approval_line, is_question, question_line, spoken_answer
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
# A question about the request holds the asking this long at most; after that the call hears _NO_ANSWER.
_ANSWER_SECONDS = 45.0
_NO_ANSWER = "I couldn't answer that just now."
_MAX_CALL_CHARS = 4000  # of each waiting tool call, as shown to the model answering the question


@dataclass
class _Ask:
    command: str = ""  # as it was put to the call (redacted): what an answer is judged against
    owed: bool = True  # to be spoken (again)
    heard: bool = False  # spoken to its end at least once
    begun: bool = False  # spoken in part: someone talked over it, maybe to refuse it
    unspeakable: bool = False  # the call has no voice for it: only the chat shows it
    answering: int = 0  # questions being answered: the request waits for them, then is asked again
    # Something else was said to the call since it was read out: until it is again, a "yes" may be meant
    # for that, so only "approve" grants it.
    interrupted: bool = False


class SpokenApprovals:
    """A runner's approvals being asked aloud, by request id. Lives on the gateway loop."""

    def __init__(self) -> None:
        self._asks: dict[str, _Ask] = {}

    def heard(self, request_id: Any) -> bool:
        ask = self._asks.get(str(request_id))
        return ask is not None and ask.heard

    def begun(self, request_id: Any) -> bool:
        ask = self._asks.get(str(request_id))
        return ask is not None and ask.begun

    def talked_over(self, request_id: str) -> None:
        """The call heard the request begin, then someone talked over it: enough to refuse it, not to grant it."""
        if (ask := self._asks.get(request_id)) is not None:
            ask.begun = True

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

    def hold(self, request_id: Any) -> Optional[_Ask]:
        """A question asked while the request waits is being answered: it is not asked until :meth:`release`."""
        if (ask := self._asks.get(str(request_id))) is not None:
            ask.answering += 1
            ask.interrupted = True
        return ask

    @staticmethod
    def release(held: Optional[_Ask]) -> None:
        if held is not None:
            held.answering -= 1
            held.owed = held.interrupted = True

    def interrupted(self, request_id: Any) -> bool:
        ask = self._asks.get(str(request_id))
        return ask is not None and ask.interrupted

    async def ask(self, session_key: str, request_id: str, speak: Callable[[Callable[[], bool]], Any]) -> None:
        """Speak one approval when it is the session's oldest, and again whenever it is owed, until it
        is settled. ``speak(still_wanted)`` returns True once the line played to its end, None when the
        call has no voice for it; talked over or failed, it is asked again and stays unheard."""
        ask = self._asks.setdefault(request_id, _Ask())

        def pending() -> bool:
            return any(a["request_id"] == request_id for a in list_gateway_approval_authority(session_key))

        def wanted() -> bool:
            return not ask.answering and pending()

        def is_oldest() -> bool:
            return oldest_approval_id(session_key) == request_id

        try:
            asked_at = time.monotonic()
            while pending():
                if not ask.answering and (ask.owed or time.monotonic() - asked_at > _REPEAT_SECONDS) and is_oldest():
                    ask.owed = False
                    played = await speak(wanted)
                    ask.heard = bool(played) or ask.heard
                    ask.interrupted = ask.interrupted and not played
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
    if the call was asked it or can only be shown it. Denying the only one, or one the call heard begin, is
    always allowed."""
    asks, request_id = spoken_approvals(runner), oldest_approval_id(session_key)
    if asks.heard(request_id) or asks.shown_only(request_id):
        return request_id
    only_one = len(list_gateway_approval_authority(session_key)) == 1
    return request_id if command.startswith("/deny") and (only_one or asks.begun(request_id)) else None


def spoken_approvals(runner: Any) -> SpokenApprovals:
    """The runner's one :class:`SpokenApprovals`, created on first use."""
    return runner.__dict__.setdefault("_spoken_approvals", SpokenApprovals())


async def _speak(runner: Any, source: Any, line: str, still_wanted: Callable[[], bool], *,
                 whole: bool = True,
                 on_talked_over: Optional[Callable[[], None]] = None) -> Optional[bool]:
    """Say *line* in *source*'s call. None when nothing can say it there (no call, spoken lines off, or
    Grok Voice, which speaks its own notice); False when it was no longer wanted or never played (``whole``:
    to its end; a line cut off is said again)."""
    for _attempt in range(_MAX_ATTEMPTS):
        guild_id, adapter = runner._voice_ack_guild_for(source), runner._delivery_adapter_for(source)
        if not still_wanted():
            return False
        if progress_lines_for(adapter, guild_id) is None:
            return None
        session_for = getattr(adapter, "voice_realtime_session", None)
        if session_for is not None and session_for(guild_id) is not None:
            return None
        if await speak_progress_line(adapter, source, guild_id, line, still_wanted, whole=whole,
                                     on_talked_over=on_talked_over):
            return True
        await asyncio.sleep(_RETRY_SECONDS)
    logger.warning("A prompt could not be spoken in the call yet; it is in the chat (chat=%s)", source.chat_id)
    return False


def _in_call(turn: Any) -> Any:
    """The turn's runner when its chat has a live call to speak in, else None."""
    runner, source = getattr(turn, "_runner", None), getattr(turn._ctx, "source", None)
    voice_guild_for = getattr(runner, "_voice_ack_guild_for", None)
    return runner if voice_guild_for is not None and voice_guild_for(source) is not None else None


def _said(session_key: str, request_id: Optional[str], command: str) -> str:
    """*command* as a call hears it: of a file edit, which file; the diff that follows is for the chat."""
    return command.partition("\n\n")[0] if gateway_approval_changes(session_key, request_id) else command


def ask_approval_aloud(turn: Any, request_id: Optional[str], command: str, reason: str) -> None:
    """Agent thread: the turn's chat is being asked to approve *command* (already redacted)."""
    runner, ctx = _in_call(turn), turn._ctx
    if runner is None or not request_id:
        return
    command = _said(ctx.session_key or "", request_id, command)
    line, asks = approval_line(command, reason), spoken_approvals(runner)
    asks.expect(request_id, command)
    if turn._schedule(asks.ask(ctx.session_key or "", request_id,
                               lambda wanted: _speak(runner, ctx.source, line, wanted,
                                                     on_talked_over=lambda: asks.talked_over(request_id))),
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
    heard = asks.heard(request_id)
    answer = spoken_answer(event.text or "",
                           asks.command(request_id) or _said(session_key, request_id, str(pending.get("command") or "")),
                           heard=heard and not asks.interrupted(request_id),
                           shown=heard or asks.shown_only(request_id), begun=asks.begun(request_id))
    event.spoken_approval_id = request_id if answer else None
    if answer is None:
        logger.info("Speech during a pending approval was not an answer; asking again (session=%s)", session_key)
        asks.ask_again(request_id)
    return answer


def answer_question_aloud(runner: Any, event: MessageEvent, session_key: str) -> bool:
    """True when *event* is a question said in the call while an approval waits: it is answered now, the
    request stays open and is asked again after the answer. Nothing said here can settle the request.
    Also True for a "yes" too close to such an answer to count: the repeated request is its reply."""
    if not speech_holds_for_approval(event, session_key) or runner._mute_drops(event):
        return False
    asks, request_id = spoken_approvals(runner), oldest_approval_id(session_key)
    if asks.interrupted(request_id) and \
            (spoken_answer(event.text or "", asks.command(request_id), heard=True) or ("",))[0] == "approve":
        return True
    if not is_question(event.text or ""):
        return False
    held = asks.hold(request_id)  # now, or the asking loop would speak first
    runner._track_background_task(_answer_question(runner, event, session_key, held))
    return True


async def _answer_question(runner: Any, event: MessageEvent, session_key: str, held: Optional[_Ask]) -> None:
    source, asks = event.source, spoken_approvals(runner)
    stops = runner._route_stop_epoch(session_key)

    def wanted() -> bool:  # an approval given meanwhile leaves the question to be answered; /stop does not
        return runner._route_stop_epoch(session_key) == stops

    try:
        try:
            answer = await asyncio.wait_for(
                _side_answer(runner, source, event.text or "", held.command if held else ""), _ANSWER_SECONDS)
        except Exception:
            logger.warning("A question asked during a pending approval was not answered (session=%s)",
                           session_key, exc_info=True)
            answer = ""
        answer = answer or _NO_ANSWER
        # That request may be settled by now: the next one must not take a "yes" said to this answer.
        asks.release(held)
        held = asks.hold(oldest_approval_id(session_key))
        adapter = runner._delivery_adapter_for(source)
        if adapter is not None and wanted():
            await asyncio.gather(
                runner._send_busy_reply(event, adapter, answer),
                _speak(runner, source, adapter.prepare_tts_text(answer), wanted, whole=False),
                return_exceptions=True)
    finally:
        asks.release(held)


async def _side_answer(runner: Any, source: Any, question: str, command: str) -> str:
    refusal, history, options = await runner._side_question_inputs(source, mid_turn=True)
    if refusal:
        raise RuntimeError(refusal)
    return await asyncio.to_thread(answer_side_question, _question_in_context(question, command, history),
                                   history, **options)


def _question_in_context(question: str, command: str, history: list[dict[str, Any]]) -> str:
    """*question* with what the side model's snapshot leaves out: the running turn, whose waiting tool
    call is usually what "What's in it?" is about."""
    turn = history[len(trim_snapshot_for_fork(history)):]
    done = {message.get("tool_call_id") for message in turn}
    waiting = [call.get("function") or {} for message in turn for call in message.get("tool_calls") or ()
               if call.get("id") not in done]
    calls = "\n".join(  # redacted like the request itself (this may be read out), before a cut can split a secret
        redact_approval_display(f"{call.get('name')} {call.get('arguments')}")[:_MAX_CALL_CHARS] for call in waiting)
    return (
        f"{question}\n\n[Said aloud in a voice call while a tool request of yours waits for the user's approval. "
        f"It has not run yet: {command}\nThe current turn so far, missing from the conversation above:\n"
        f"{redact_approval_display(render_history_for_side_question(turn), prose=True)}\n"
        f"Tool calls with no result yet:\n{calls}\n"
        "Your answer is read out, so use one or two short spoken sentences without markdown. Do not ask for the "
        "approval or anything else: the request is repeated after your answer. You cannot change it; if they want "
        "something else, tell them to say no and what to do instead.]")


def prompt_waits_for_speech(session_key: str) -> bool:
    """True while an approval or a clarify question is open: the next utterance answers it, so it is
    never joined to the request that raised it."""
    from approval.clarify_gateway import has_pending
    return has_blocking_approval(session_key) or has_pending(session_key)
