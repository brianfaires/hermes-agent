"""Spoken progress lines: a turn's short mid-turn commentary ("Checking the logs.") spoken in the
Discord call the turn is bound to, so a long ask is not minutes of silence.

The agent emits commentary through ``interim_assistant_callback`` before it runs the tools that
commentary describes. In a mixed call each short line is synthesized on the configured provider and
voice, then queued on the adapter's ``voice_progress_lines`` (``reserve`` / ``play``): lines play in
the order they were written, never over other speech or a person talking, and are dropped once the
reply starts, the call changes or the turn ends. The text still goes to the chat as before; only the
audio is new. Each line's outcome (heard, cut off, dropped, text only) goes to the adapter's
``record_voice_delivery`` (the Discord plugin's delivery ledger) so the model learns what the call
actually heard. A turn whose reply the call speaks while the model writes it (streaming TTS) speaks
its commentary through that stream instead, so no line repeats it.
"""

import asyncio
import contextlib
import logging
import os
import time
from typing import Any, Callable, Optional

from gateway.call_policy import note_tts_chars, note_turn_start
from gateway.call_policy.echo import note_spoken
from gateway.platforms.base_auto_tts import _profile_scope, _synthesize
from gateway.voice_line_stream import open_line_stream

logger = logging.getLogger(__name__)

# Commentary longer than this is not a progress line (an attempted answer, a long aside): it stays
# text-only.
MAX_LINE_CHARS = 160
# Spoken lines per turn; the rest stay text-only.
MAX_LINES_PER_TURN = 6
# Delivery outcomes reported to the adapter's ``record_voice_delivery``.
SPOKEN, CUT, DROPPED, TEXT_ONLY = "spoken", "cut", "dropped", "text_only"
PROGRESS = "progress line"
# A cut line with less audible speech than this was not heard at all: reported as dropped.
AUDIBLE_SECONDS = 0.1


def record_line(adapter: Any, guild_id: int, status: str, text: str, *, speaker=None, **detail) -> None:
    """Note one line's outcome on the call's delivery ledger, for the person whose turn wrote it;
    never raises (a ledger failure must not cost the line its text or audio)."""
    record = getattr(adapter, "record_voice_delivery", None)
    if callable(record):
        with contextlib.suppress(Exception):  # health: allow BLE001 -- best-effort report to the adapter's ledger
            record(guild_id, PROGRESS, status, text, speaker=speaker, **detail)


def record_text_only(adapter: Any, guild_id: int, text: str, reason: str, *, speaker=None) -> None:
    """Commentary in a voice-call turn that is not spoken (too long, over the per-turn cap)."""
    spoken = " ".join(str(text or "").split())
    if spoken:
        record_line(adapter, guild_id, TEXT_ONLY, spoken, speaker=speaker, reason=reason)


def _record_outcome(adapter: Any, guild_id: int, line: str, ticket: Any, speaker) -> None:
    """Heard in full, cut off partway, or dropped (not started, or stopped before it was audible)."""
    if ticket.delivery is None:
        record_line(adapter, guild_id, DROPPED, line, speaker=speaker,
                    reason=ticket.drop_reason or "it could not be played")
        return
    cut, heard, total = ticket.delivery
    reason = ticket.cut_reason or ""
    if not cut:
        record_line(adapter, guild_id, SPOKEN, line, speaker=speaker)
    elif heard < AUDIBLE_SECONDS:  # stopped in the silence before it
        record_line(adapter, guild_id, DROPPED, line, speaker=speaker, reason=reason)
    else:
        record_line(adapter, guild_id, CUT, line, speaker=speaker, heard_seconds=heard, total_seconds=total,
                    reason=reason)


def progress_lines_for(adapter: Any, guild_id: Optional[int]) -> Any:
    """The adapter's progress-line queue when lines can play in ``guild_id``'s call, else None."""
    lines = getattr(adapter, "voice_progress_lines", None)
    if guild_id is None or lines is None or not lines.enabled(guild_id):
        return None
    return lines


def progress_line(adapter: Any, text: str) -> Optional[str]:
    """The speakable form of ``text`` (markdown stripped, whitespace collapsed), or None when it is
    empty or too long to be a progress line."""
    spoken = " ".join(str(adapter.prepare_tts_text(text) or "").split())
    if not spoken or len(spoken) > MAX_LINE_CHARS:
        return None
    return spoken


async def speak_progress_line(adapter: Any, source: Any, guild_id: int, line: str,
                              still_current: Callable[[], bool],
                              turn_working: Optional[Callable[[], bool]] = None, *, whole: bool = False,
                              on_talked_over: Optional[Callable[[], None]] = None) -> bool:
    """Synthesize ``line`` in ``source``'s profile secret scope (#145151) and play it in its turn: as it
    is made where the call takes streaming speech, else once its file is ready.
    ``still_current`` turns false when the turn is interrupted or superseded; ``turn_working`` when
    the agent has its answer (a line not yet started is then dropped). Never raises; True when it
    played (``whole``: to its end, not cut off). ``on_talked_over`` is called when the call
    heard it begin and then someone spoke over it."""
    lines = adapter.voice_progress_lines
    speaker = getattr(source, "user_id", None)
    ticket = lines.reserve(guild_id)  # before any await: keeps the written order
    if ticket is None:
        if lines.enabled(guild_id):  # lines on and a mixer: the queue was full
            record_line(adapter, guild_id, DROPPED, line, speaker=speaker, reason="too many lines were already waiting")
        return False
    recorded = False
    written = time.monotonic()
    requested: Optional[str] = None
    paths: list[str] = []
    stream = None
    try:
        try:
            from gateway.platforms.base import build_auto_tts_output_path
            from tools.tts_tool import check_tts_requirements
            wanted = still_current() and lines.ticket_current(ticket)  # no paid request for a dead line
            if wanted and (stream := await open_line_stream(adapter, source, line)) is not None:
                note_tts_chars(adapter, source.chat_id, len(line))
                note_spoken(adapter, source.chat_id, line)
            elif wanted:
                async with _profile_scope(adapter, source):
                    if check_tts_requirements():
                        requested = build_auto_tts_output_path(adapter.platform)
                        paths, _error = await asyncio.to_thread(_synthesize, adapter, line, requested)
                        note_tts_chars(adapter, source.chat_id, len(line) if paths else 0)
                        note_spoken(adapter, source.chat_id, line if paths else "")
        except Exception:  # a line that fails to synthesize still releases its place below
            logger.warning("[%s] Voice progress line synthesis failed", adapter.name, exc_info=True)
        spoken = await lines.play(ticket, stream or (paths[0] if paths else None),
                                  still_current=still_current, turn_working=turn_working)
        _record_outcome(adapter, guild_id, line, ticket, speaker)
        recorded = True
        if on_talked_over is not None and ticket.talked_over and ticket.delivery[1] >= AUDIBLE_SECONDS:
            on_talked_over()
        if spoken and ticket.started_at is not None:
            logger.info("[%s] Voice progress line started %.1fs after it was written (%d chars)",
                        adapter.name, ticket.started_at - written, len(line))
        return bool(spoken) and not (whole and ticket.cut_reason is not None)
    except Exception:
        logger.warning("[%s] Voice progress line failed", adapter.name, exc_info=True)
        return False
    finally:
        if stream is not None:
            stream.stop()
        lines.release(ticket)
        if not recorded:  # cancelled or failed before its outcome was known
            ticket.cut_reason = ticket.drop_reason = "the turn was interrupted"
            _record_outcome(adapter, guild_id, line, ticket, speaker)
        for path in {requested, *paths} - {None}:
            with contextlib.suppress(OSError):
                os.remove(path)


# Tool calls the model reads back at once, so its reply follows in a second or two: no "On it." for
# them (``delegate_task`` live control and the deferred-tool catalog). None: every call to the tool.
_INSTANT_TOOLS: dict[str, Optional[frozenset]] = {
    "tool_describe": None, "tool_search": None, "delegate_task": frozenset({"list", "stop", "steer"})}


def instant_tool_call(tool_name: Any, args: Any) -> bool:
    """True for bookkeeping that answers at once (``delegate_task`` ``list``/``stop``/``steer``,
    ``tool_describe``): the turn's tool-call ack is not armed for it."""
    if tool_name not in _INSTANT_TOOLS:
        return False
    actions = _INSTANT_TOOLS[tool_name]
    return actions is None or (isinstance(args, dict) and args.get("action") in actions)


def tool_ack_still_wanted(ctx: Any) -> Callable[[], bool]:
    """Arm the turn's one tool-call ack and return what the adapter asks once its delay is up: still
    wanted only while the turn is current, has no answer yet and a tool is still running. A tool
    that finished first re-arms the ack for a later, slower call; anything else claiming the ack
    meanwhile (a spoken progress line, the streamed reply) keeps it spent."""
    fired, armed = ctx._voice_ack_fired, object()
    fired[0] = armed
    agent = ctx.agent_holder[0] if ctx.agent_holder else None

    def wanted() -> bool:
        if fired[0] is not armed or not ctx._run_still_current() or ctx.result_holder[0] is not None:
            return False
        if agent is not None and agent.get_activity_summary().get("current_tool"):
            return True
        fired[0] = False
        return False
    return wanted


def ack_context(ctx: Any) -> dict[str, Any]:
    """What a turn's first-tool-call ack also needs: the model that picks the catalog phrase, and the
    person whose delivery ledger keeps what the call heard of it."""
    agent = ctx.agent_holder[0] if ctx.agent_holder else None
    return {"model": getattr(agent, "model", "") or "", "speaker": getattr(ctx.source, "user_id", None)}


def speak_interim_commentary(turn: Any, text: str) -> None:
    """Speak a turn's interim commentary as a progress line when the turn is bound to a mixed Discord
    call. A voice failure must never cost the commentary its text delivery, so nothing escapes."""
    if (getattr(turn._ctx, "_voice_ack_guild", None) or [None])[0] is None or not str(text or "").strip():
        return
    try:
        if streamed_speech_speaks(turn):
            turn._ctx._voice_ack_fired[0] = True  # the spoken commentary stands in for the ack too
            return
        schedule_progress_line(turn, text)
    except Exception:
        logging.getLogger("gateway.run").debug("voice progress line failed", exc_info=True)  # the runner's logger


def streamed_speech_speaks(turn: Any) -> bool:
    """True when the turn's streaming TTS speaks its text in the call as it is written: the
    commentary flows through that stream (``run_turn_runner``'s interim callback feeds it)."""
    ctx = turn._ctx
    stts = (getattr(ctx, "streaming_tts_consumer_holder", None) or [None])[0]
    if stts is None or not stts.active:
        return False
    adapter = turn._runner._delivery_adapter_for(ctx.source)
    return bool(adapter is not None and adapter.supports_streaming_tts(ctx.source.chat_id, stts.audio_format))


def schedule_progress_line(turn: Any, text: str) -> None:
    """Schedule ``text`` as a short progress line for ``turn`` (a ``TurnRunner``). A line stands in for
    the generic one-time tool-call ack; the commentary's text delivery is unchanged. Grok Voice owns
    the speaker on a hand-off turn and while a session is live, as for the ack."""
    ctx = turn._ctx
    guild = ctx._voice_ack_guild[0]
    if guild is None or getattr(ctx, "voice_consult_turn", False) or not ctx._run_still_current() \
            or turn._agent_interrupted():
        return
    adapter = turn._runner._delivery_adapter_for(ctx.source)
    session_for = getattr(adapter, "voice_realtime_session", None)
    if session_for is not None and session_for(guild) is not None:
        return
    if progress_lines_for(adapter, guild) is None:
        return  # lines off or no mixer: the generic ack still plays
    line = progress_line(adapter, text)
    spoken = ctx._voice_progress_spoken
    speaker = getattr(ctx.source, "user_id", None)
    if not line:  # too long to be a progress line (or nothing speakable): the chat has it
        record_text_only(adapter, guild, text, "too long or not speakable as a progress line", speaker=speaker)
        return
    if spoken[0] >= MAX_LINES_PER_TURN:
        record_text_only(adapter, guild, line, "past the spoken-line limit for this turn", speaker=speaker)
        return
    spoken[0] += 1
    ctx._voice_ack_fired[0] = True
    result_holder = ctx.result_holder

    def still_current() -> bool:
        return bool(ctx._run_still_current()) and not turn._agent_interrupted()

    def turn_working() -> bool:  # False once the agent produced its answer
        return result_holder[0] is None
    turn._schedule(speak_progress_line(adapter, ctx.source, guild, line, still_current, turn_working),
                   "voice progress scheduling error", loop=ctx._voice_ack_loop)


def voice_delivery_reader(ctx, runner):
    """A turn's reader of its Discord call's delivery ledger (the Discord plugin's
    ``voice/delivery.py``), or None when the turn is not bound to a mixed call or is a Grok Voice
    hand-off (its reply goes to the voice model, not the person). Reads only this chat's and this
    person's entries."""
    guild = (getattr(ctx, "_voice_ack_guild", None) or [None])[0]
    if guild is None or getattr(ctx, "voice_consult_turn", False):
        return None
    take = getattr(runner._delivery_adapter_for(ctx.source), "take_voice_delivery_notice", None)
    if not callable(take):
        return None
    chat_id, speaker = ctx.source.chat_id, getattr(ctx.source, "user_id", None)
    return lambda: take(guild, chat_id, speaker)


def turn_sidecar_notes(ctx, runner, agent) -> list:
    """A turn's must-deliver notes. A turn bound to a mixed Discord call also learns what the call
    actually heard: outcomes pending now ride the user message's sidecar notes (never the chat
    display); later ones ride the next tool round through ``agent.turn_notice_callback``, rebound
    every turn so a reused agent never reads another turn's call."""
    notes = runner._consume_pending_turn_sidecar_notes(ctx.session_key)
    note_turn_start(ctx, runner)
    voice_notice = voice_delivery_reader(ctx, runner)
    agent.turn_notice_callback = voice_notice
    if voice_notice is not None and (pending := voice_notice()):
        notes = [*notes, pending]
    return notes
