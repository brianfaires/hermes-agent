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
        paths, requested_path = await adapter._synthesize_auto_tts(text_content, event.source)
    caption_delivered = False
    for index, path in enumerate(paths):
        try:
            caption_delivered |= await adapter._play_tts_file(
                event, text_content, path, index == 0, metadata, record_delivery)
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)
    if not paths and requested_path is not None:
        with contextlib.suppress(OSError):
            os.remove(requested_path)
    return bool(paths), caption_delivered
