"""The silence that ends a spoken utterance in a Discord call is the configured wait
(``discord.voice_endpoint.unclear_ms``), read when the call starts, not a built-in constant."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from gateway.run import GatewayRunner
from hermes_constants import get_hermes_home
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice.receiver import VoiceReceiver

_GUILD, _SSRC, _USER = 1, 100, 42


async def _utterances_after(silence_s: float) -> int:
    """One poll of the real listen loop, the call wired by the gateway, a second of speech that
    stopped *silence_s* ago; returns how many utterances reached the gateway."""
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    object.__new__(GatewayRunner)._bind_voice_input_callback(adapter)
    adapter._voice_input_callback = callback = AsyncMock()
    adapter._voice_text_channels = {_GUILD: 700}
    adapter._is_allowed_user = MagicMock(return_value=True)
    adapter._reset_voice_timeout = MagicMock()
    receiver = VoiceReceiver(SimpleNamespace())
    receiver.map_ssrc(_SSRC, _USER)
    receiver._buffers[_SSRC].extend(bytes(VoiceReceiver.SAMPLE_RATE * VoiceReceiver.CHANNELS * 2))
    receiver._last_packet_time[_SSRC] = time.monotonic() - silence_s
    adapter._voice_receivers[_GUILD] = receiver
    receiver._running = True
    check = receiver.check_silence

    def once() -> list[tuple[int, bytes]]:
        receiver._running = False
        return check()

    receiver.check_silence = once
    with patch("plugins.platforms.discord.voice.receiver.VoiceReceiver.pcm_to_wav"), \
         patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": "what broke on the ingest box"}):
        await adapter._voice_listen_loop(_GUILD)
    return callback.await_count


@pytest.mark.asyncio
@pytest.mark.parametrize("unclear_ms,silence_s,heard", [
    (3000, 2.0, 0),   # longer than the built-in 1.5 s, shorter than the configured wait: still listening
    (3000, 3.2, 1),
    (800, 1.0, 1),    # a shorter wait ends it sooner than the built-in one would
    (None, 1.0, 0),   # unset: the shipped 1500 ms
    (None, 1.7, 1),
])
async def test_the_configured_wait_decides_when_an_utterance_ends(unclear_ms, silence_s, heard):
    endpoint = {} if unclear_ms is None else {"voice_endpoint": {"unclear_ms": unclear_ms}}
    (get_hermes_home() / "config.yaml").write_text(json.dumps({"discord": endpoint}), encoding="utf-8")
    assert await _utterances_after(silence_s) == heard
