"""Spoken progress lines: a turn's short mid-turn commentary ("Checking the logs.") spoken in the
Discord call the turn is bound to, so a long ask is not minutes of silence.

The agent emits commentary through ``interim_assistant_callback`` before it runs the tools that
commentary describes. In a mixed call each short line is synthesized on the configured provider and
voice, then queued on the adapter's ``voice_progress_lines`` (``reserve`` / ``play``): lines play in
the order they were written, never over other speech or a person talking, and are dropped once the
reply starts, the call changes or the turn ends. The text still goes to the chat as before; only the
audio is new.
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
# text-only.
MAX_LINE_CHARS = 160
# Spoken lines per turn; the rest stay text-only.
MAX_LINES_PER_TURN = 6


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
                              turn_working: Optional[Callable[[], bool]] = None) -> bool:
    """Synthesize ``line`` in ``source``'s profile secret scope (#145151) and play it in its turn.
    ``still_current`` turns false when the turn is interrupted or superseded; ``turn_working`` when
    the agent has its answer (a line not yet started is then dropped). Never raises; True when it
    played."""
    lines = adapter.voice_progress_lines
    ticket = lines.reserve(guild_id)  # before any await: keeps the written order
    if ticket is None:
        return False
    written = time.monotonic()
    requested: Optional[str] = None
    paths: list[str] = []
    try:
        try:
            from gateway.platforms.base import build_auto_tts_output_path
            from tools.tts_tool import check_tts_requirements
            if still_current() and lines.ticket_current(ticket):  # no paid request for a dead line
                async with _profile_scope(adapter, source):
                    if check_tts_requirements():
                        requested = build_auto_tts_output_path(adapter.platform)
                        paths, _error = await asyncio.to_thread(_synthesize, adapter, line, requested)
        except Exception:  # a line that fails to synthesize still releases its place below
            logger.warning("[%s] Voice progress line synthesis failed", adapter.name, exc_info=True)
        spoken = await lines.play(ticket, paths[0] if paths else None,
                                  still_current=still_current, turn_working=turn_working)
        if spoken and ticket.started_at is not None:
            logger.info("[%s] Voice progress line started %.1fs after it was written (%d chars)",
                        adapter.name, ticket.started_at - written, len(line))
        return bool(spoken)
    except Exception:
        logger.warning("[%s] Voice progress line failed", adapter.name, exc_info=True)
        return False
    finally:
        lines.release(ticket)
        for path in {requested, *paths} - {None}:
            with contextlib.suppress(OSError):
                os.remove(path)
