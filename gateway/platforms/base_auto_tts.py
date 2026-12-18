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

from agent.i18n import t
from agent.redact_phone_policy import redact_for_chat_egress
from gateway.platforms.base import _thread_metadata_for_source
from gateway.voice_summary import armed_final_summary, summary_replaces_auto_tts

logger = logging.getLogger(__name__)

# Bounds how long a reply's speech waits for its ack to finish (a short phrase takes a second or two).
VOICE_ACK_REPLY_WAIT_SECONDS = 10.0


class VoiceAckReply(str):
    """Command reply whose spoken form is a voice event acknowledgement it already scheduled (a
    spoken ``/model`` says the catalog's short model-switch phrase). Auto-TTS reads the text only
    when no ack played; the text itself is still posted. ``ack_tasks`` are the scheduled acks."""
    ack_tasks: tuple

    def __new__(cls, text: str, ack_tasks):
        instance = super().__new__(cls, text)
        instance.ack_tasks = tuple(ack_tasks)
        return instance


async def voice_ack_played(response) -> bool:
    """True when a :class:`VoiceAckReply`'s ack played; an ack still pending past the bound, failed
    or skipped is False, so the reply is read aloud as before."""
    tasks = response.ack_tasks if isinstance(response, VoiceAckReply) else ()
    if not tasks:
        return False
    done, _pending = await asyncio.wait(tasks, timeout=VOICE_ACK_REPLY_WAIT_SECONDS)
    return any(not task.cancelled() and task.exception() is None and task.result() is True for task in done)


def _profile_scope(adapter, source) -> contextlib.AbstractAsyncContextManager:
    """The runner's secret-hydrating scope for ``source``; a no-op without a runner."""
    resolve = getattr(getattr(adapter, "gateway_runner", None), "_async_profile_scope_for_source", None)
    if not callable(resolve) or source is None:
        return contextlib.nullcontext()
    return resolve(source)


def reply_speaker_scope(adapter, source) -> contextlib.AbstractContextManager:
    """The adapter's context naming who a reply being played answers (Discord's voice delivery
    ledger keeps its outcome for that person); a no-op elsewhere."""
    enter = getattr(adapter, "voice_reply_speaker", None)
    return enter(source) if callable(enter) else contextlib.nullcontext()


def _synthesize(adapter, text: str, output_path: str) -> tuple[list[str], Optional[str]]:
    """Worker-thread half: run the TTS tool -> ``(existing files, None)`` or ``([], why it failed)``."""
    from tools.tts_tool import text_to_speech_tool
    tts_data = json.loads(text_to_speech_tool(text=text, output_path=output_path))
    if not tts_data.get("success", True):
        error = tts_data.get("error") or "unknown tool error"
        logger.warning("[%s] Auto-TTS failed: %s", adapter.name, error)
        return [], error
    raw_tts_paths = tts_data.get("file_paths") or [tts_data.get("file_path")]
    paths = [str(path) for path in raw_tts_paths if path and Path(path).exists()]
    return paths, None if paths else "the speech engine wrote no audio file"


async def _attempt(adapter, text_content: str, output_path_for) -> tuple[list[str], Optional[str], Optional[str]]:
    """``(paths, requested_path, error)``: audio, or why there is none; ``([], None, None)`` when the
    reply has nothing speakable (neither a failure nor a recovery)."""
    requested_path = None
    try:
        from tools.tts_tool import check_tts_requirements
        if not check_tts_requirements():  # a dropped voice reply is never silent (#151261)
            logger.warning("[%s] Auto-TTS skipped: TTS provider requirements not met", adapter.name)
            return [], None, "no text-to-speech provider is available"
        speech_text = adapter.prepare_tts_text(text_content)
        if not speech_text:
            logger.debug("[%s] Auto-TTS skipped: nothing speakable after markdown cleanup", adapter.name)
            return [], None, None
        requested_path = output_path_for(adapter.platform)
        paths, error = await asyncio.to_thread(_synthesize, adapter, speech_text, requested_path)
        return paths, requested_path, error
    except Exception as tts_err:  # an auto voice reply never fails the text reply it accompanies
        logger.warning("[%s] Auto-TTS failed: %s", adapter.name, tts_err, exc_info=True)
        return [], requested_path, str(tts_err) or type(tts_err).__name__


async def synthesize_auto_tts(adapter, text_content: str, source, output_path_for) -> tuple[list[str], Optional[str]]:
    """``(existing_paths, requested_path)``; empty/None on failure (logged, never raised, and the chat
    is told once why its voice reply is missing). ``output_path_for(platform)`` builds the
    platform-aware temp path (``.ogg`` for Opus platforms)."""
    paths: list[str] = []
    requested_path = None
    try:
        async with _profile_scope(adapter, source):  # the notice renders + masks in this profile too
            paths, requested_path, error = await _attempt(adapter, text_content, output_path_for)
            if paths or error is not None:
                await report_voice_reply(adapter, source, error)
    except Exception as scope_err:  # entering the routed scope failed: same contract, never raised
        logger.warning("[%s] Auto-TTS failed: %s", adapter.name, scope_err, exc_info=True)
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


async def _plan_clips(adapter, source, text_content: str) -> list[str]:
    """The reply's clips in ``source``'s profile scope; [] when this path cannot run."""
    from speech.synthesis.streaming import plan_reply_clips
    from tools.tts_tool import check_tts_requirements
    try:
        async with _profile_scope(adapter, source):
            if not check_tts_requirements():
                return []
            return plan_reply_clips(adapter.prepare_tts_text(text_content))
    except Exception as plan_err:  # the whole-file path still speaks the reply
        logger.warning("[%s] Streamed TTS setup failed; speaking the whole reply: %s",
                       adapter.name, plan_err, exc_info=True)
        return []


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
    clips = await _plan_clips(adapter, source, text_content)
    if len(clips) < 2:
        return None  # one clip is the whole-file request
    # ``halt`` stops clips that have not started: set once the reply ends for any reason (played
    # out, a clip failed, the adapter stopped pulling, the caller was cancelled).
    gate, halt = asyncio.Semaphore(_CLIP_SYNTH_CONCURRENCY), asyncio.Event()

    async def synthesize_clip(text: str) -> tuple[Optional[str], list[str]]:
        """One retry after a short pause: a refused request (e.g. the provider's concurrency cap,
        which frees as soon as another request finishes) must not cut a reply short. Never raises."""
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
                        paths, _error = await asyncio.to_thread(_synthesize, adapter, text, requested)
                except Exception as clip_err:  # the retry, then the end of the reply, handles it
                    logger.warning("[%s] Streamed TTS clip attempt %d failed: %s", adapter.name, attempt,
                                   clip_err, exc_info=True)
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
        await report_voice_reply(adapter, source, None)  # audio played: re-arm the failure notice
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


async def report_voice_reply(adapter, source, error: Optional[str]) -> None:
    """Tell the chat ONCE per failure streak why its voice reply is missing (a rejected key fails
    every reply the same way; the text reply stands); ``error=None`` (audio produced) re-arms it.
    A channel diagnostic: ``emit_warning`` honours ``display.suppress_warning_notifications``, the
    send is interim (never closes a stream), the reason is egress-redacted and capped, and a notice
    that did not go out is retried on the next failure. Never raises: the text reply must go out."""
    if source is None:
        return
    chat_id = str(source.chat_id)
    # Per adapter (one bot/profile), created on first use: base.py's __init__ is at its size cap.
    told = adapter.__dict__.setdefault("_voice_reply_failure_told", set())
    if error is None or chat_id in told:
        if error is None:
            told.discard(chat_id)
        return
    told.add(chat_id)
    try:
        reason = redact_for_chat_egress(" ".join(str(error).split()))[:300]
        metadata = {**(_thread_metadata_for_source(source) or {}), "_interim_send": True}
        result = await adapter.emit_warning(chat_id, t("gateway.voice.reply_failed", error=reason),
                                            metadata=metadata, logical_platform=source.platform)
        if result is not None and not result.success:
            told.discard(chat_id)  # not delivered: the next failure tries again
    except Exception as e:
        told.discard(chat_id)
        logger.warning("[%s] voice reply failure notice not delivered: %s", adapter.name, e, exc_info=True)


async def speak_reply(adapter, event, session_key: str, generation: Optional[int], response: Any,
                      extracted, metadata: dict, record_delivery: Callable) -> tuple[bool, bool]:
    """Synthesize and play a voice-input reply before its text, for every reply sender: the adapter
    task (``_process_message_background``) and ``session_ingress.deliver_response`` (busy follow-ups,
    recovered replies sent by ``deliver_settled``, relay consumer replies). The runner skips its own
    voice reply for voice input on the premise that this runs, so a sender without it leaves the
    reply silent. A reply whose spoken summary will run speaks only that summary, after its text.
    ``(synthesized, caption_delivered)``; generated files are removed afterwards."""
    text_content = extracted.text_content
    paths, requested_path = [], None
    runner = getattr(adapter, "gateway_runner", None)
    if adapter._wants_auto_tts(event, session_key, generation, text_content, extracted.media_files) \
            and not await voice_ack_played(response) \
            and not summary_replaces_auto_tts(runner, armed_final_summary(runner, event, session_key)):
        with reply_speaker_scope(adapter, event.source):
            spoken = await speak_streamed(adapter, event, text_content, record_delivery)
        if spoken is not None:
            return spoken, False
        paths, requested_path = await adapter._synthesize_auto_tts(text_content, event.source)
    caption_delivered = False
    for index, path in enumerate(paths):
        try:
            with reply_speaker_scope(adapter, event.source):
                caption_delivered |= await adapter._play_tts_file(
                    event, text_content, path, index == 0, metadata, record_delivery)
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)
    if not paths and requested_path is not None:
        with contextlib.suppress(OSError):
            os.remove(requested_path)
    return bool(paths), caption_delivered
