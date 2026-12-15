"""Spoken progress lines: a turn's short mid-turn commentary ("Checking the logs.") spoken in the
Discord call the turn is bound to, so a long ask is not minutes of silence.

The agent emits commentary through ``interim_assistant_callback`` before it runs the tools that
commentary describes. In a mixed Discord call each short line is synthesized on the configured
provider and voice, then queued in the adapter (``reserve_voice_progress`` /
``play_voice_progress``): lines play in the order they were written, never over other speech or a
person talking, and are dropped once the reply starts, the call changes or the turn ends. The text
still goes to the chat as before; only the audio is new.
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
    ticket = adapter.reserve_voice_progress(guild_id)  # before any await: keeps the written order
    if ticket is None:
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
        for path in {requested, *paths} - {None}:
            with contextlib.suppress(OSError):
                os.remove(path)
