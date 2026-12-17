"""Spoken progress lines: a turn's short mid-turn commentary ("Checking the logs.") spoken in the
Discord call the turn is bound to, so a long ask is not minutes of silence.

The agent emits commentary through ``interim_assistant_callback`` before it runs the tools that
commentary describes. In a mixed Discord call each short line is synthesized on the configured
provider and voice, then queued in the adapter (``reserve_voice_progress`` /
``play_voice_progress``): lines play in the order they were written, never over other speech or a
person talking, and are dropped once the reply starts, the call changes or the turn ends. The text
still goes to the chat as before; only the audio is new. Each line's outcome (heard, cut off,
dropped, text only) goes to the adapter's ``record_voice_delivery`` (the Discord plugin's
voice_delivery ledger) so the model learns what was actually heard.
"""

import asyncio
import contextlib
import logging
import os
import time
from typing import Any, Callable, Optional

from gateway.platforms.base_auto_tts import _profile_scope, _synthesize

logger = logging.getLogger(__name__)

# Commentary longer than this is not a progress line (an attempted answer, a long aside): it stays
# text-only. The guidance asks for about eight words.
MAX_LINE_CHARS = 160
# Spoken lines per turn; the rest stay text-only.
MAX_LINES_PER_TURN = 6
# Delivery outcomes reported to the adapter's ``record_voice_delivery`` (the Discord plugin's
# voice_delivery ledger, which tells the model what the call actually heard).
SPOKEN, CUT, DROPPED, TEXT_ONLY = "spoken", "cut", "dropped", "text_only"
PROGRESS = "progress line"


# A cut line with less audible speech than this was not heard at all: reported as dropped.
AUDIBLE_SECONDS = 0.1


def record_line(adapter: Any, guild_id: int, status: str, text: str, *, speaker=None, **detail) -> None:
    """Note one line's outcome on the call's delivery ledger, for the person whose turn wrote it;
    never raises."""
    record = getattr(adapter, "record_voice_delivery", None)
    if callable(record):
        with contextlib.suppress(Exception):
            record(guild_id, PROGRESS, status, text, speaker=speaker, **detail)


def record_text_only(adapter: Any, guild_id: int, text: str, reason: str, *, speaker=None) -> None:
    """Commentary in a voice-call turn that is not spoken (too long, over the per-turn cap)."""
    spoken = " ".join(str(text or "").split())
    if spoken:
        record_line(adapter, guild_id, TEXT_ONLY, spoken, speaker=speaker, reason=reason)


def progress_line(adapter: Any, text: str) -> Optional[str]:
    """The speakable form of ``text`` (markdown stripped, whitespace collapsed), or None when it is
    empty or too long to be a progress line."""
    prepare = getattr(adapter, "prepare_tts_text", None)
    try:
        spoken = prepare(text) if callable(prepare) else text
    except Exception:
        return None
    spoken = " ".join(str(spoken or "").split())
    if not spoken or len(spoken) > MAX_LINE_CHARS:
        return None
    return spoken


async def speak_progress_line(adapter: Any, source: Any, guild_id: int, line: str,
                              still_current: Callable[[], bool],
                              turn_working: Optional[Callable[[], bool]] = None) -> bool:
    """Synthesize ``line`` in ``source``'s profile secret scope (#145151) and play it in its turn.
    ``still_current`` turns false when the turn is interrupted or superseded; ``turn_working`` when
    the agent has its answer (a line not yet started is then dropped). Never raises; True when it
    played."""
    speaker = getattr(source, "user_id", None)
    ticket = adapter.reserve_voice_progress(guild_id)  # before any await: keeps the written order
    if ticket is None:
        enabled = getattr(adapter, "voice_progress_enabled", None)
        if callable(enabled) and enabled(guild_id):  # lines on and a mixer: the queue was full
            record_line(adapter, guild_id, DROPPED, line, speaker=speaker,
                        reason="too many lines were already waiting")
        return False
    written = time.monotonic()
    requested: Optional[str] = None
    paths: list[str] = []
    try:
        try:
            from gateway.platforms.base import build_auto_tts_output_path
            from tools.tts_tool import check_tts_requirements
            if still_current() and adapter.voice_progress_ticket_current(ticket):  # no paid request for a dead line
                async with _profile_scope(adapter, source):
                    if check_tts_requirements():
                        requested = build_auto_tts_output_path(adapter.platform)
                        paths = await asyncio.to_thread(_synthesize, line, requested)
        except Exception as err:
            logger.warning("[%s] Voice progress line synthesis failed: %s", getattr(adapter, "name", "?"), err)
        spoken = await adapter.play_voice_progress(ticket, paths[0] if paths else None,
                                                   still_current=still_current, turn_working=turn_working)
        _record_outcome(adapter, guild_id, line, ticket, bool(spoken), speaker)
        started = getattr(ticket, "started_at", None)
        if spoken and started is not None:
            logger.info("[%s] Voice progress line started %.1fs after it was written (%d chars)",
                        getattr(adapter, "name", "?"), started - written, len(line))
        return bool(spoken)
    except Exception:
        logger.warning("[%s] Voice progress line failed", getattr(adapter, "name", "?"), exc_info=True)
        return False
    finally:
        adapter.release_voice_progress(ticket)
        if not getattr(ticket, "recorded", False):  # cancelled before an outcome was known
            heard = getattr(ticket, "heard", None)
            if heard and heard[0]:
                ticket.cut_reason = "the turn was interrupted"
                _record_outcome(adapter, guild_id, line, ticket, True, speaker)
            else:
                record_line(adapter, guild_id, DROPPED, line, speaker=speaker, reason="the turn was interrupted")
        for path in {requested, *paths} - {None}:
            with contextlib.suppress(OSError):
                os.remove(path)


def _record_outcome(adapter: Any, guild_id: int, line: str, ticket: Any, spoken: bool, speaker) -> None:
    ticket.recorded = True
    if not spoken:
        reason = getattr(ticket, "drop_reason", None) or "it could not be played"
        record_line(adapter, guild_id, DROPPED, line, speaker=speaker, reason=reason)
        return
    cut, heard, total = getattr(ticket, "heard", None) or (False, None, None)
    reason = getattr(ticket, "cut_reason", None) or ""
    if not cut:
        record_line(adapter, guild_id, SPOKEN, line, speaker=speaker)
    elif heard is not None and heard < AUDIBLE_SECONDS:  # stopped in the silence before it
        record_line(adapter, guild_id, DROPPED, line, speaker=speaker, reason=reason)
    else:
        record_line(adapter, guild_id, CUT, line, speaker=speaker, heard_seconds=heard, total_seconds=total,
                    reason=reason)
