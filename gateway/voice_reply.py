"""How a reply to voice input is spoken before its text (fork-owned): the one step every reply sender
runs (:func:`speak_reply`), sentence clips streamed into a Discord call, and command replies whose
spoken form is an event acknowledgement. Whole-file synthesis is upstream's
``gateway/platforms/base_auto_tts.py``."""

import asyncio
import contextlib
import logging
import os
import time
from typing import Any, Callable, Optional

from gateway.call_policy import SpokenReply, note_tts_chars, spoken_line
from gateway.call_policy.echo import note_spoken
from gateway.platforms.base import AudioFormat, SendResult
from gateway.platforms.base_auto_tts import _profile_scope, _synthesize, report_voice_reply

logger = logging.getLogger("gateway.platforms.base_auto_tts")  # log-record parity with the origin module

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


def reply_speaker_scope(adapter, source, *, answers: bool = True) -> contextlib.AbstractContextManager:
    """The adapter's context naming who a reply being played answers (Discord's voice delivery
    ledger keeps its outcome for that person); a no-op elsewhere. A reply opens one as it starts to
    play, so opening it also tells the runner that person's spoken request is answered; ``answers``
    False for one opened before any audio (a streamed reply, which says so when first audible)."""
    if answers and callable(started := getattr(getattr(adapter, "gateway_runner", None), "_voice_reply_started", None)):
        started(source)
    enter = getattr(adapter, "voice_reply_speaker", None)
    return enter(source) if callable(enter) else contextlib.nullcontext()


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
    from speech.synthesis.reply_clips import plan_reply_clips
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


async def _speak_as_made(adapter, source, text_content: str, record_delivery: Callable) -> Optional[bool]:
    """Speak a finished reply (a command's answer) as the provider makes it, through the stream a reply
    still being written uses. True once all of it is with the call, which plays on; None when the call
    or the provider does not stream, or nothing became audible."""
    supports = getattr(adapter, "supports_streaming_tts", None)
    if not callable(supports) or not supports(source.chat_id, AudioFormat()):
        return None
    from gateway.streaming_tts_consumer import StreamingTTSConsumer
    from tools.tts_tool import _load_tts_config
    speech = None
    try:
        async with _profile_scope(adapter, source):
            speech = StreamingTTSConsumer(adapter, source.chat_id, _load_tts_config(), asyncio.get_running_loop())
            if not speech.active:
                return None
            speech.start()
            speech.on_delta(adapter.prepare_tts_text(text_content))
            speech.finish()
            # Waited on from outside: cancelling the reply then stops its speech instead of being swallowed.
            waiting = asyncio.ensure_future(speech.wait_complete())
            try:
                await asyncio.wait({waiting})
            except asyncio.CancelledError:
                speech.abort("the reply was cancelled")
                raise
            if not speech.done:
                speech.abort("streaming TTS finalisation timeout")
    except Exception as err:  # never fail the text reply: the older paths speak it if nothing played
        logger.warning("[%s] Speaking the reply as it is made failed: %s", adapter.name, err, exc_info=True)
        if speech is not None:
            speech.abort("the reply failed")
    if speech is None or not speech.suppress_whole_file:
        return None
    record_delivery(SendResult(success=True))
    await report_voice_reply(adapter, source, None)  # audio played: re-arm the failure notice
    return True


async def speak_streamed(adapter, event, text_content: str, record_delivery: Callable) -> Optional[bool]:
    """Speak a reply as it synthesizes, on an adapter that can play clips as they land (a mixed
    Discord call): ``plan_reply_clips`` cuts it into sentence clips, synthesized in order two at a
    time on the configured provider and voice, and the first plays as soon as it is ready instead
    of after the whole reply. Each clip's synthesis enters ``source``'s profile scope (#145151).

    ``None`` when this path does not apply or nothing became audible (one clip only, the first
    clip failed, the call went away): the caller synthesizes the whole reply as before. A later
    clip failing ends the reply after what already played; it never restarts from the top.

    A call that takes streaming speech hears it as it is made instead (:func:`_speak_as_made`)."""
    probe: Any = getattr(adapter, "streams_tts_for_chat", None)
    play: Any = getattr(adapter, "play_tts_clips", None)
    source = event.source
    if not (callable(probe) and callable(play) and probe(source.chat_id)):
        return None
    if await _speak_as_made(adapter, source, text_content, record_delivery):
        return True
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
                    note_tts_chars(adapter, source.chat_id, len(text) if paths else 0)
                    note_spoken(adapter, source.chat_id, text if paths else "")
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


def _spoken_form(event, generation: Optional[int], response: Any, text_content: str) -> str:
    """What the call hears for a reply: a :class:`SpokenReply`'s own spoken form; for the reply to a
    spoken slash command that no agent turn wrote (``generation`` is None: the command answered
    itself), its one short line; otherwise the whole reply."""
    if isinstance(response, SpokenReply):
        return response.spoken
    if generation is None and event.get_command():
        return spoken_line(text_content) or text_content
    return text_content


async def speak_reply(adapter, event, session_key: str, generation: Optional[int], response: Any,
                      extracted, metadata: dict, record_delivery: Callable) -> tuple[bool, bool]:
    """Synthesize and play a voice-input reply before its text, for every reply sender: the adapter
    task (``_process_message_background``) and ``session_ingress.deliver_response`` (busy follow-ups,
    recovered replies sent by ``deliver_settled``, relay consumer replies). The runner skips its own
    voice reply for voice input on the premise that this runs, so a sender without it leaves the
    reply silent. A command's reply speaks its short form (:func:`_spoken_form`) and posts in full.
    ``(synthesized, caption_delivered)``; generated files are removed afterwards."""
    text_content = extracted.text_content
    paths, requested_path = [], None
    if adapter._wants_auto_tts(event, session_key, generation, text_content, extracted.media_files) \
            and not await voice_ack_played(response):
        said = _spoken_form(event, generation, response, text_content)
        with reply_speaker_scope(adapter, event.source):
            spoken = await speak_streamed(adapter, event, said, record_delivery)
        if spoken is not None:
            return spoken, False
        paths, requested_path = await adapter._synthesize_auto_tts(said, event.source)
        note_tts_chars(adapter, event.source.chat_id, len(said or "") if paths else 0)
        note_spoken(adapter, event.source.chat_id, said if paths else "")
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
