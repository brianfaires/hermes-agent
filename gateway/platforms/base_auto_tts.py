"""Post-handler auto-TTS for ``BasePlatformAdapter`` (voice reply to a voice note): synthesis and
the speak-before-text step every reply sender runs.

Runs after the message handler returned, so the routed profile's secret scope that wrapped the
turn is gone. Under a multiplexed gateway an unscoped provider read (``GEMINI_BASE_URL``, a plugin
provider's key in ``is_available``) raises ``UnscopedSecretError`` and the voice reply is lost, so
synthesis re-enters the scope of the profile that serves ``source`` (#145151).
"""

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.voice_summary import armed_final_summary, summary_replaces_auto_tts

logger = logging.getLogger(__name__)


def _profile_scope(adapter, source) -> contextlib.AbstractAsyncContextManager:
    """The runner's secret-hydrating scope for ``source``; a no-op without a runner."""
    resolve = getattr(getattr(adapter, "gateway_runner", None), "_async_profile_scope_for_source", None)
    if not callable(resolve) or source is None:
        return contextlib.nullcontext()
    return resolve(source)


def _reply_speaker(adapter, source) -> contextlib.AbstractContextManager:
    """The adapter's context naming who a reply being played answers (Discord's voice delivery
    status keeps it for that person); a no-op elsewhere."""
    enter = getattr(adapter, "voice_reply_speaker", None)
    if not callable(enter):
        return contextlib.nullcontext()
    try:
        return enter(source)
    except Exception:
        return contextlib.nullcontext()


def _synthesize(text: str, output_path: str) -> list[str]:
    """Worker-thread half: run the TTS tool and keep the files it reports that exist."""
    from tools.tts_tool import text_to_speech_tool
    tts_data = json.loads(text_to_speech_tool(text=text, output_path=output_path))
    if not tts_data.get("success", True):
        return []
    raw_tts_paths = tts_data.get("file_paths") or [tts_data.get("file_path")]
    return [str(path) for path in raw_tts_paths if path and Path(path).exists()]


async def synthesize_auto_tts(adapter, text_content: str, source, output_path_for) -> tuple[list[str], Optional[str]]:
    """``(existing_paths, requested_path)``; empty/None on failure (logged, never raised).
    ``output_path_for(platform)`` builds the platform-aware temp path (``.ogg`` for Opus platforms)."""
    paths: list[str] = []
    requested_path = None
    try:
        from tools.tts_tool import check_tts_requirements
        async with _profile_scope(adapter, source):
            if check_tts_requirements():
                speech_text = adapter.prepare_tts_text(text_content)
                if not speech_text:
                    raise ValueError("Empty text after markdown cleanup")
                requested_path = output_path_for(adapter.platform)
                paths = await asyncio.to_thread(_synthesize, speech_text, requested_path)
    except Exception as tts_err:  # an auto voice reply never fails the text reply it accompanies
        logger.warning("[%s] Auto-TTS failed: %s", adapter.name, tts_err, exc_info=True)
    return paths, requested_path


# Clips synthesized at once: the one playing next plus one ahead. Each clip plays for several times
# its synthesis time, so two keep the queue ahead without pressing the provider's concurrency cap.
_CLIP_SYNTH_CONCURRENCY = 2
_CLIP_RETRY_PAUSE_SECONDS = 0.75
# Clip syntheses still running after their reply ended (cancelled, stopped, failed): held until they
# finish so their files are removed, never cancelled mid-request (the worker thread would orphan them).
_ORPHANED_CLIPS: set = set()


def _discard_clip_files(task: "asyncio.Task") -> None:
    _ORPHANED_CLIPS.discard(task)
    if task.cancelled() or task.exception() is not None:
        return
    requested, paths = task.result()
    for path in {requested, *paths} - {None}:
        with contextlib.suppress(OSError):
            os.remove(path)


async def speak_streamed(adapter, event, text_content: str, record_delivery: Callable) -> Optional[bool]:
    """Speak a reply as it synthesizes, on an adapter that can play clips as they land (a mixed
    Discord call): ``plan_reply_clips`` cuts it into sentence clips, synthesized in order two at a
    time on the configured provider and voice, and the first plays as soon as it is ready instead
    of after the whole reply. Each clip's synthesis enters ``source``'s profile scope (#145151).

    ``None`` when this path does not apply or nothing became audible (one clip only, the first
    clip failed, the call went away): the caller synthesizes the whole reply as before. A later
    clip failing ends the reply after what already played; it never restarts from the top."""
    probe: Any = getattr(adapter, "streams_tts_for_chat", None)
    play: Any = getattr(adapter, "play_tts_clips", None)
    source = event.source
    if not (callable(probe) and callable(play) and probe(source.chat_id)):
        return None
    from gateway.platforms.base import build_auto_tts_output_path  # base imports this module
    try:
        from tools.tts_streaming import plan_reply_clips
        from tools.tts_tool import check_tts_requirements
        async with _profile_scope(adapter, source):
            if not check_tts_requirements():
                return None
            clips = plan_reply_clips(adapter.prepare_tts_text(text_content))
    except Exception as plan_err:
        logger.warning("[%s] Streamed TTS setup failed; speaking the whole reply: %s", adapter.name, plan_err)
        return None
    if len(clips) < 2:
        return None  # one clip is the whole-file request
    # ``halt`` stops clips that have not started: set once the reply ends for any reason (played
    # out, a clip failed, the adapter stopped pulling, the caller was cancelled).
    gate, halt = asyncio.Semaphore(_CLIP_SYNTH_CONCURRENCY), asyncio.Event()

    async def synthesize_clip(text: str) -> tuple[Optional[str], list[str]]:
        """One retry after a short pause: a refused request (e.g. the provider's concurrency cap,
        which frees as soon as another request finishes) must not cut a reply short. Never raises;
        failed requests are not billed."""
        async with gate:  # FIFO: clips start in reply order
            requested, paths = None, []
            for attempt in (1, 2):
                if attempt == 2:
                    await asyncio.sleep(_CLIP_RETRY_PAUSE_SECONDS)
                if halt.is_set():
                    break
                try:
                    if requested is not None:
                        with contextlib.suppress(OSError):
                            os.remove(requested)
                    requested = build_auto_tts_output_path(adapter.platform)
                    async with _profile_scope(adapter, source):
                        paths = await asyncio.to_thread(_synthesize, text, requested)
                except Exception as clip_err:
                    logger.warning("[%s] Streamed TTS clip attempt %d failed: %s", adapter.name, attempt, clip_err)
                if paths:
                    break
            return requested, paths

    started = time.monotonic()
    tasks = [asyncio.ensure_future(synthesize_clip(text)) for text in clips]
    every_clip = [False]  # every clip was handed over: the reply did not end on a failed synthesis

    async def clip_paths():
        try:
            for index, task in enumerate(tasks):
                _requested, paths = await asyncio.shield(task)
                if not paths:
                    logger.warning("[%s] Streamed TTS clip %d/%d produced no audio; the reply ends there",
                                   adapter.name, index + 1, len(tasks))
                    return
                for path in paths:
                    yield path
            every_clip[0] = True
        finally:
            halt.set()

    try:
        if not (await asyncio.shield(tasks[0]))[1]:
            return None  # nothing audible: the whole-file path tries the reply once more
        first_ready = time.monotonic() - started
        try:
            result = await play(source.chat_id, clip_paths(), complete=lambda: every_clip[0])
        except Exception as play_err:  # never fail the text reply; never replay audio that may have played
            logger.warning("[%s] Streamed TTS playback failed: %s", adapter.name, play_err, exc_info=True)
            return False
        if not getattr(result, "success", False):
            return None
        record_delivery(result)
        logger.info("[%s] Streamed TTS reply: %d clips, first clip ready %.1fs after synthesis began (%d chars)",
                    adapter.name, len(clips), first_ready, sum(map(len, clips)))
        return True
    finally:
        halt.set()
        for task in tasks:
            if task.done():
                _discard_clip_files(task)
            else:
                _ORPHANED_CLIPS.add(task)
                task.add_done_callback(_discard_clip_files)


async def speak_reply(adapter, event, session_key: str, generation: Optional[int], response: Any,
                      extracted, metadata: dict, record_delivery: Callable) -> tuple[bool, bool]:
    """Synthesize and play a voice-input reply before its text, for BOTH reply senders: the adapter
    task (``_process_message_background``) and the session FIFO's observer
    (``session_ingress.deliver_response``), which sends every busy follow-up. The runner skips its
    own voice reply for voice input on the premise that this runs, so a sender without it leaves the
    reply silent. ``(synthesized, caption_delivered)``; generated files are removed afterwards."""
    from gateway.platforms.base import voice_ack_played  # base imports this module
    text_content = extracted.text_content
    paths, requested_path = [], None
    runner = adapter.gateway_runner
    if adapter._wants_auto_tts(event, session_key, generation, text_content, extracted.media_files) \
            and not await voice_ack_played(response) \
            and not summary_replaces_auto_tts(runner, armed_final_summary(runner, event, session_key)):
        with _reply_speaker(adapter, event.source):
            spoken = await speak_streamed(adapter, event, text_content, record_delivery)
        if spoken is not None:
            return spoken, False
        paths, requested_path = await adapter._synthesize_auto_tts(text_content, event.source)
    caption_delivered = False
    for index, path in enumerate(paths):
        try:
            with _reply_speaker(adapter, event.source):
                caption_delivered |= await adapter._play_tts_file(
                    event, text_content, path, index == 0, metadata, record_delivery)
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)
    if not paths and requested_path is not None:
        with contextlib.suppress(OSError):
            os.remove(requested_path)
    return bool(paths), caption_delivered
