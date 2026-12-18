"""Check-ins before the bot leaves a silent call.

The adapter's inactivity timer task (``_reset_voice_timeout`` -> ``_voice_timeout_handler``) runs
:func:`wait_out_silence`. After ``interval`` silent seconds
(``discord.voice_channel_inactivity_timeout_seconds``) the bot speaks one short nudge in the call,
again at 2·interval ... (cycles-1)·interval, and the caller leaves at cycles·interval
(``discord.voice_channel_inactivity_cycles``). Activity (someone speaking, a reply, an ack, a progress
line) cancels the task and arms a fresh one, restarting the whole cycle. A nudge plays through the
adapter's normal play path with ``counts_as_activity=False``, so it never restarts the cycle itself.

A nudge is skipped, not delayed, while the bot is already speaking or someone is talking: the cycle
keeps its time, so the next check-in or the leave still comes on schedule. Nudges are spoken only,
never posted to the text channel.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import tempfile
import uuid
from contextlib import nullcontext, suppress
from typing import Any, Optional

from plugins.platforms.discord.voice.delivery import reply_speaker

logger = logging.getLogger(__name__)

NUDGES = ("Still there?", "Anybody here?", "I feel ghosted.", "Hello? Anyone?", "Did I lose you?",
          "Just me in here?")
DEFAULT_CYCLES = 3


def pick_nudge(previous: Optional[str]) -> str:
    """A random nudge other than the one just spoken."""
    return random.choice([n for n in NUDGES if n != previous])


def _mode_off(adapter: Any, guild_id: int) -> bool:
    """``/voice off`` keeps the bot in the channel: only the bot's own audio would count as
    activity there, so it would otherwise nudge and leave on every cycle."""
    text_ch_id = adapter._voice_text_channels.get(guild_id)
    mode_getter = getattr(adapter, "_voice_mode_getter", None)
    if text_ch_id is None or mode_getter is None:
        return False
    try:
        return mode_getter(str(text_ch_id)) == "off"
    except Exception:  # the runner's getter; a failure must not kill the timer task
        logger.warning("Voice mode lookup failed (guild=%d); treating the call as on", guild_id, exc_info=True)
        return False


def _busy(adapter: Any, guild_id: int) -> Optional[str]:
    try:
        return _busy_reason(adapter, guild_id)
    except Exception:  # a failed probe must not kill the timer task, or the bot never leaves
        logger.warning("Voice idle nudge busy check failed (guild=%d); skipping", guild_id, exc_info=True)
        return "busy check failed"


def _busy_reason(adapter: Any, guild_id: int) -> Optional[str]:
    mixer = adapter._voice_mixers.get(guild_id)
    if mixer is not None and mixer.speech_active:
        return "the bot is speaking"
    vc = adapter._voice_clients.get(guild_id)
    if mixer is None and vc is not None and vc.is_playing():
        return "the bot is speaking"
    if adapter.voice_progress_lines.line_playing(guild_id):
        return "a progress line is playing"
    receiver = adapter._voice_receivers.get(guild_id)
    if receiver is not None and receiver.someone_speaking():
        return "someone is talking"
    return None


def _new_audio_path() -> str:
    directory = os.path.join(tempfile.gettempdir(), "hermes_voice")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"nudge_{uuid.uuid4().hex[:12]}.mp3")


def _audio_written(result: dict[str, Any], path: str) -> bool:
    return bool(result.get("success")) and os.path.isfile(path)


def _discard(paths: set[str]) -> None:
    for path in paths:
        with suppress(OSError):  # best-effort temp cleanup
            os.unlink(path)


def _discard_late(paths: set[str], task: asyncio.Future[dict[str, Any]]) -> None:
    """Done-callback for a synthesis that outlived its cancelled caller: drop whatever it wrote."""
    late = set(paths)
    if not task.cancelled() and task.exception() is None:
        late.add(task.result().get("file_path") or "")
    _discard({p for p in late if p})


async def speak_nudge(adapter: Any, guild_id: int, phrase: str) -> bool:
    """Synthesize ``phrase`` under the call owner's profile scope and play it without touching the
    inactivity timer. True when it played."""
    audio_path = await asyncio.to_thread(_new_audio_path)
    paths = {audio_path}

    async def _synthesize() -> dict[str, Any]:
        # No turn scope here (a timer task): bind the bot's owner profile, as the STT path does.
        scope = getattr(adapter, "_voice_stt_scope", None)
        async with (scope() if callable(scope) else nullcontext()):
            return await adapter._text_to_speech(phrase, audio_path)

    synthesis = asyncio.ensure_future(_synthesize())
    try:
        try:
            result = await asyncio.shield(synthesis)
        except asyncio.CancelledError:
            # Activity cancelled the timer mid-synthesis; the TTS thread keeps running and would leave
            # its file behind, so clean up when it finishes.
            synthesis.add_done_callback(lambda task: _discard_late(paths, task))
            raise
        actual = result.get("file_path", audio_path)
        paths.add(actual)
        if not await asyncio.to_thread(_audio_written, result, actual):
            logger.info("Voice idle nudge not played (guild=%d): text-to-speech failed: %s",
                        guild_id, result.get("error") or "no audio file")
            return False
        # Synthesis takes a second or more: someone may have started talking, or a line started.
        if reason := _busy(adapter, guild_id):
            logger.info("Voice idle nudge skipped after synthesis (guild=%d): %s", guild_id, reason)
            return False
        # The timer task was armed inside the reply that last played, so it inherited that reply's
        # speaker; a nudge answers nobody and must not land in their delivery ledger.
        with reply_speaker(None):
            return await adapter.play_in_voice_channel(guild_id, actual, counts_as_activity=False)
    finally:
        # Synchronous on purpose: this also runs when activity cancels the timer mid-nudge, where a
        # further await could be cancelled again and leak the file. Unlinking a short clip is cheap.
        if synthesis.done():
            _discard(paths)


async def wait_out_silence(adapter: Any, guild_id: int, interval: int, cycles: int) -> bool:
    """Sleep through ``cycles`` silent intervals, nudging after each but the last. True when the call
    stayed silent throughout (time to leave); False when ``/voice off`` keeps the bot in the call.

    The time a nudge takes (synthesis + playback) comes off the next wait, so check-ins land at
    t, 2t, ... and the leave at N·t rather than drifting by each nudge's length."""
    loop = asyncio.get_running_loop()
    previous: Optional[str] = None
    spent = 0.0
    for _ in range(max(1, cycles) - 1):
        await asyncio.sleep(max(0.0, interval - spent))
        spent = 0.0
        if _mode_off(adapter, guild_id):
            return False
        if reason := _busy(adapter, guild_id):
            logger.info("Voice idle nudge skipped (guild=%d): %s", guild_id, reason)
            continue
        previous = pick_nudge(previous)
        started = loop.time()
        try:
            await speak_nudge(adapter, guild_id, previous)
        except Exception:  # a failed check-in must not stop the timer, or the bot never leaves
            logger.warning("Voice idle nudge failed (guild=%d)", guild_id, exc_info=True)
        spent = loop.time() - started
    await asyncio.sleep(max(0.0, interval - spent))
    return not _mode_off(adapter, guild_id)
