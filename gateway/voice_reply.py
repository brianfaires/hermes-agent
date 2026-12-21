"""How a reply to voice input is spoken before its text (fork-owned): the one step every reply sender
runs (:func:`speak_reply`) and command replies whose
spoken form is an event acknowledgement. Whole-file synthesis is upstream's
``gateway/platforms/base_auto_tts.py``."""

import asyncio
import contextlib
import logging
import os
from typing import Any, Callable, Optional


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


def reply_speaker_scope(adapter, source) -> contextlib.AbstractContextManager:
    """The adapter's context naming who a reply being played answers (Discord's voice delivery
    ledger keeps its outcome for that person); a no-op elsewhere."""
    enter = getattr(adapter, "voice_reply_speaker", None)
    return enter(source) if callable(enter) else contextlib.nullcontext()


async def speak_reply(adapter, event, session_key: str, generation: Optional[int], response: Any,
                      extracted, metadata: dict, record_delivery: Callable) -> tuple[bool, bool]:
    """Synthesize and play a voice-input reply before its text, for every reply sender: the adapter
    task (``_process_message_background``) and ``session_ingress.deliver_response`` (busy follow-ups,
    recovered replies sent by ``deliver_settled``, relay consumer replies). The runner skips its own
    voice reply for voice input on the premise that this runs, so a sender without it leaves the
    reply silent.
    ``(synthesized, caption_delivered)``; generated files are removed afterwards."""
    text_content = extracted.text_content
    paths, requested_path = [], None
    if adapter._wants_auto_tts(event, session_key, generation, text_content, extracted.media_files) \
            and not await voice_ack_played(response):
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
